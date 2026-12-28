"""
Browser checks of the selection draft writer of sync_draft.js on a page shaped like a NetBox sync page.

HTMX loads in the head without a global, and the plugin scripts end the body. The test server keeps the
draft (row states, VRF choices and the revision), answers the draft commands, and renders the page and
single rows from it, so the page behaves as it does against the plugin. A test can hold any request, so
it decides the order in which the answers arrive.
"""

import json
import re
from email.parser import BytesParser
from email.policy import HTTP
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Error, expect

from test_sync_cache_browser import _navigation_loader, _serve_page_scripts, _sync_document

PAGE_URL = "https://plugin.example.com/dcim/devices/1/librenms-sync/"
SELECTION_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/ip-selection/?server_key=default"
CHOICE_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/ip-selection/choice/?server_key=default"
CLEAR_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/ip-selection/clear/?server_key=default"
MANAGEMENT_URL = (
    "https://plugin.example.com/plugins/librenms_plugin/device/1/ip-selection/management/?server_key=default"
)
ROW_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/ip-row/"
SUBMIT_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/sync-ip-addresses/"
FRAGMENT_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/sync-cache-fragment/ipaddresses/"
REFRESH_URL = "https://plugin.example.com/plugins/librenms_plugin/devices/1/ipaddress-sync/"
FILTER_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/sync-tab-filter/ipaddresses/"
MOVE_URL = "https://plugin.example.com/plugins/librenms_plugin/ip-addresses/7/move-to-winner/"
VRF_URL = "https://plugin.example.com/plugins/librenms_plugin/device/1/ip-row-vrf/"
HELP_URL = "https://plugin.example.com/plugins/librenms_plugin/help/"
ROWS = ("198.18.0.1/24", "198.18.0.2/24", "198.18.0.3/24", "198.18.0.4/24")
MESSAGES = '<div id="django-messages" hx-swap-oob="true"><div class="toast">Created IP addresses</div></div>'
# The management rows: one that the page shows and one that no page shows.
MANAGEMENT_ROW = ROWS[3]
OFF_PAGE_MANAGEMENT_ROW = "198.18.0.9/24"
# Rows of the VLAN table; the row 300 has no single scope. test_vlan_selection_draft.py compares them with the tab.
VLAN_ROWS = (Path(__file__).parent / "vlan_rows.html").read_text()
# The answer to a submit whose page did not show the whole selection.
UNDISCLOSED = "Nothing was synced."
# The page of a blocked server selection: the page shell without the sync tabs.
BLOCKED_BODY = '<div id="server-selection-blocked">Select a LibreNMS server.</div>'


def _form_fields(request):
    """Return the fields of a multipart or urlencoded POST body."""
    content_type = request.headers.get("content-type", "")
    body = request.post_data_buffer or b""
    if content_type.startswith("multipart/form-data"):
        message = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
        return {
            part.get_param("name", header="content-disposition"): part.get_content() for part in message.iter_parts()
        }
    return {key: values[0] for key, values in parse_qs(body.decode()).items()}


class _DraftServer:
    """
    Keep one draft and serve the page, the row reads, the tab fragment and the draft commands from it.

    The server handles each request when it arrives, as the plugin does; a held request only delays its answer.
    """

    def __init__(self, page):
        self.page = page
        self.revision = 5
        self.draft_id = "draft-1"
        self.checked = set()
        self.vrfs = dict.fromkeys(ROWS, "")
        self.renders = 0
        self.hold = set()
        self.held = []
        self.commands = []
        self.reads = []
        self.submits = []
        self.answers = {}
        # The VRFs that another window deleted: a choice of one is refused (404) every time.
        self.deleted_vrfs = set()
        # The submit answer names no revision, as after another window's change during the submit.
        self.changed_during_submit = False
        # False renders the page of a tab without a draft table.
        self.shows_table = True
        # The rows that a row action synced, and the rows whose row action asks for a confirmation first.
        self.synced = set()
        self.conflicts = set()
        # The rows that the bulk submits wrote.
        self.written = set()
        # A migrated device's Move moved its IP to the winner.
        self.moved = False
        # The status of a page READ; a blocked server selection renders a page without the sync tabs.
        self.page_status = 200
        self.filter_status = 200
        # False answers a filter without its page URL, as a login page after the session ended does.
        self.filter_page_url = True
        # The revision header of a bulk submit answer; None names the draft's revision.
        self.submit_revision = None
        self.blocked = False
        # True renders the cables pane for ?tab=cables; else every tab shows the IP pane.
        self.panes = False
        # The tab that the server remembers for a URL without one, and the server that the page names.
        self.remembered_tab = "ipaddresses"
        self.server_key = ""
        # The Set Primary IP toggle, as the page query keeps it.
        self.primary = False
        # The query of the page READ or filter that rendered the shown content.
        self.shown_query = "tab=ipaddresses"
        # An answer of the next row READ instead of the row, and the revision header of the next draft command's answer.
        self.row_answers = []
        self.revision_headers = []
        # True drops every row READ before it reaches the server.
        self.abort_rows = False
        # The markup of the table rows, or None to render the rows of the draft.
        self.rows_html = None
        # More controls of the tab content, for example the openers of other dialogs.
        self.controls = ""
        self.errors = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        _serve_page_scripts(page)
        routes = {
            f"{PAGE_URL}**": "page",
            SELECTION_URL: "selection",
            CHOICE_URL: "choice",
            CLEAR_URL: "clear",
            MANAGEMENT_URL: "management",
            f"{ROW_URL}**": "row",
            f"{SUBMIT_URL}**": "submit",
            FRAGMENT_URL: "fragment",
            REFRESH_URL: "refresh",
            f"{FILTER_URL}**": "filter",
            MOVE_URL: "move",
            f"{VRF_URL}**": "vrf",
            HELP_URL: "help",
        }
        for url, kind in routes.items():
            page.route(url, self._handler(kind))

    def _handler(self, kind):
        # Playwright passes the request as a second argument to a handler that takes two.
        return lambda route: self._take(kind, route)

    def _take(self, kind, route):
        request = route.request
        if (kind == "page" and request.headers.get("hx-request") == "true") or kind in ("row", "fragment", "filter"):
            self.reads.append(request.url)
        elif kind in ("selection", "choice", "clear", "management"):
            self.commands.append((kind, _form_fields(request)))
        elif kind in ("submit", "vrf"):
            self.submits.append(_form_fields(request))
        if kind == "row" and self.abort_rows:
            route.abort()
            return
        answer = self._answer(kind, request)
        if kind in self.hold:
            self.held.append((kind, route, answer))
        else:
            route.fulfill(**answer)

    def _answer(self, kind, request):
        """Handle one request as the plugin does, and return its answer."""
        if kind == "page":
            status = (self.answers.get("page") or [self.page_status]).pop(0)
            if request.headers.get("hx-request") == "true" and status != 200:
                return {"status": status, "body": ""}
            if self.blocked:
                return {"status": 200, "content_type": "text/html", "body": _sync_document(BLOCKED_BODY)}
            query = urlsplit(request.url).query
            self.shown_query = query
            tab = self.remembered_tab = parse_qs(query).get("tab", [self.remembered_tab])[0]
            return {"status": 200, "content_type": "text/html", "body": _sync_document(self.body(tab))}
        if kind == "row":
            key = parse_qs(urlsplit(request.url).query)["key"][0]
            body = self.row_answers.pop(0) if self.row_answers else self.row(key)
            return {"status": 200, "content_type": "text/html", "body": body}
        if kind == "fragment":
            return {"status": 200, "content_type": "text/html", "body": self.content()}
        if kind == "filter":
            status = (self.answers.get("filter") or [self.filter_status]).pop(0)
            if status != 200:
                return {"status": status, "body": ""}
            query = urlsplit(request.url).query
            self.shown_query = query
            return {
                "status": 200,
                "content_type": "text/html",
                "body": self.content(),
                "headers": {"X-Sync-Page-Url": f"{PAGE_URL}?{query}"} if self.filter_page_url else {},
            }
        if kind == "refresh":
            # A data refresh starts the draft of the new snapshot.
            self.draft_id, self.revision, self.checked = f"{self.draft_id}+", 0, set()
            return {"status": 200, "content_type": "text/html", "body": self.content()}
        if kind == "submit":
            return self._submit(_form_fields(request))
        if kind == "vrf":
            return {
                "status": 200,
                "body": MESSAGES,
                "headers": {"HX-Reswap": "none", "HX-Trigger": json.dumps({"lnms-results-stale": None})},
            }
        if kind == "help":
            return {"status": 200, "content_type": "text/html", "body": '<div class="modal-body">Help</div>'}
        if kind == "move":
            # The plugin's answer to an htmx move: the messages out of band, and the event that reads the tab again.
            self.moved = True
            headers = {"HX-Reswap": "none", "HX-Trigger": json.dumps({"lnms-results-stale": None})}
            return {"status": 200, "body": MESSAGES, "headers": headers}
        return self._command(kind, _form_fields(request))

    def _submit(self, fields):
        # The plugin's answer to an htmx sync: the messages out of band, and the event that reads the tab again.
        headers = {"HX-Reswap": "none", "HX-Trigger": json.dumps({"lnms-results-stale": None})}
        if "force_conflict" in fields:
            self.synced.add(fields["force_conflict"])
            # The written row leaves the draft.
            self.revision += 1
            closing = json.dumps({"lnms-results-stale": None, "closeModal": None})
            headers.update({"HX-Trigger": closing, "X-Draft-Revision": str(self.revision)})
            return {"status": 200, "body": MESSAGES, "headers": headers}
        if fields.get("sync_one") in self.conflicts:
            return {"status": 200, "content_type": "text/html", "body": self.confirmation(fields["sync_one"])}
        if "sync_one" in fields:
            self.synced.add(fields["sync_one"])
            return {"status": 200, "body": MESSAGES, "headers": headers}
        if int(fields["expected_revision"]) != self.revision:
            return {"status": 200, "body": "", "headers": headers}
        shown, checked = set(json.loads(fields["shown"])), set(json.loads(fields["checked"]))
        hidden = self.checked - shown
        if self.checked & shown != checked or (hidden and _digest(hidden) != fields["hidden_rows"]):
            return {"status": 409, "content_type": "text/plain", "body": UNDISCLOSED}
        # The claim takes the rows and the writer writes them all.
        self.revision += 1
        self.written |= self.checked
        self.checked = set()
        if self.changed_during_submit:
            self.revision += 1
            return {"status": 200, "body": "", "headers": headers}
        revision = self.submit_revision or str(self.revision)
        return {"status": 200, "body": "", "headers": {**headers, "X-Draft-Revision": revision}}

    def _command(self, kind, fields):
        status = (self.answers.get(kind) or [204]).pop(0)
        if kind == "choice" and fields["value"] in self.deleted_vrfs:
            status = 404
        if status == 204 and int(fields["expected_revision"]) != self.revision:
            status = 409
        if status != 204:
            return {"status": status, "body": ""}
        if self.revision_headers:
            # An answer that is not the draft's (a proxy or a login page) applies nothing.
            headers = {
                "X-Draft-Revision": self.revision_headers.pop(0),
                "X-Draft-Hidden": "0",
                "X-Draft-Hidden-Rows": "",
            }
            return {"status": 204, "body": "", "headers": headers}
        headers = {}
        if kind == "selection":
            for key, value in json.loads(fields["assignments"]).items():
                (self.checked.add if value["state"] == "on" else self.checked.discard)(key)
        elif kind == "choice":
            self.vrfs[fields["row"]] = fields["value"]
            self.checked.discard(fields["row"])
            headers["HX-Trigger"] = json.dumps({"lnms-row-stale": {"key": fields["row"]}})
        elif kind == "clear":
            self.checked &= set(json.loads(fields["shown"]))
        else:
            # Set Primary IP selects or clears the management rows whose evidence the page showed.
            rows = set(json.loads(fields["evidence"]))
            self.primary = fields["selected"] == "on"
            (self.checked.update if fields["selected"] == "on" else self.checked.difference_update)(rows)
            headers["HX-Trigger"] = json.dumps({"lnms-results-stale": None})
        self.revision += 1
        headers["X-Draft-Revision"] = str(self.revision)
        hidden = self.checked - set(json.loads(fields["shown"]))
        headers |= {"X-Draft-Hidden": str(len(hidden)), "X-Draft-Hidden-Rows": _digest(hidden)}
        return {"status": 204, "body": "", "headers": headers}

    def change_elsewhere(self):
        """Change the draft as another window of the user does."""
        self.revision += 1

    def row(self, key):
        self.renders += 1
        checked = " checked" if key in self.checked else ""
        vrf = self.vrfs[key]
        options = "".join(
            f'<option value="{value}"{" selected" if value == vrf else ""}>{label}</option>'
            for value, label in (("", "Global"), ("5", "Blue"), ("9", "Red"))
        )
        management = ' data-mgmt-ip="true"' if key == MANAGEMENT_ROW else ""
        status = (
            "Synced" if key in self.synced else f'<button type="submit" name="sync_one" value="{key}">Create</button>'
        )

        return f"""<tr data-row-key="{key}" data-evidence="token-{key}-{vrf}" data-rendered="{self.renders}"{management}
            hx-get="{ROW_URL}?key={key}" hx-trigger="librenms:row-read" hx-target="this" hx-swap="outerHTML"
            hx-sync="this:replace" hx-params="none">
            <td data-col="selection"><input type="checkbox" name="select" value="{key}"{checked}></td>
            <td data-col="vrf"><select class="form-select vrf-select" data-draft-choice="vrf">{options}</select>
              <button type="submit" name="create_vrf" value="{key}" formaction="{VRF_URL}"
                      data-confirm="Create the VRF of this row?">Create VRF</button></td>
            <td data-col="status">{status}</td></tr>"""

    @staticmethod
    def confirmation(key):
        """Render the dialog that asks to confirm the change of one row."""
        return f"""{MESSAGES}<div class="modal-header"><h5 class="modal-title">Confirm IP address changes</h5></div>
            <form hx-post="{SUBMIT_URL}" hx-target="#htmx-modal-content" hx-swap="innerHTML"
                  data-draft-command="confirm">
              <input type="hidden" name="csrfmiddlewaretoken" value="csrf-test">
              <input type="checkbox" name="force_conflict" value="{key}" checked>
              <button id="cancel-change" type="button" data-bs-dismiss="modal">Cancel</button>
              <button id="confirm-change" type="submit" name="force_selected" value="1">Force selected</button>
            </form>"""

    def content(self):
        """Render the IP tab content: the refresh button and the sync form with the draft table."""
        search = parse_qs(self.shown_query).get("ipaddresses_q", ["198.18"])[0]
        shown = [key for key in ROWS if search in key]
        rows = self.rows_html or "".join(self.row(key) for key in shown)
        hidden = len(self.checked - set(shown))
        notice = f"""<style>.d-none {{ display: none }}</style>
            <div class="{"" if hidden else "d-none"}" data-hidden-selection>
              <span data-hidden-one class="{"" if hidden == 1 else "d-none"}">1 row</span>
              <span data-hidden-many class="{"d-none" if hidden == 1 else ""}"><b data-hidden-count>{hidden}</b> rows</span>
              <button type="button" data-clear-hidden>Clear</button></div>"""
        # The table's token of the shown row is older than the row's own: a row READ changed the row since.
        management = {
            MANAGEMENT_ROW: "token-from-the-table",
            OFF_PAGE_MANAGEMENT_ROW: f"token-{OFF_PAGE_MANAGEMENT_ROW}-",
        }
        # As in the real tab, a refresh replaces the filter form, and a filter answer replaces only the results.
        return f"""<form id="ipaddresses_filter-form" class="sync-filter-form" hx-get="{FILTER_URL}"
                    hx-trigger="submit, input delay:500ms from:#filter-q" hx-target="#ipaddress-sync-content-results"
                    hx-select="#ipaddress-sync-content-results > *" hx-swap="innerHTML"
                    hx-sync="#librenms-sync-nav:queue last">
                <input id="filter-q" class="sync-filter-search" name="ipaddresses_q" value="{escape(search)}">
              </form>
              <div id="ipaddress-sync-content-results" data-sync-filter-tab="ipaddresses">
              <output id="shown-query">{escape(self.shown_query)}</output>
              <button id="refresh" type="button" hx-post="{REFRESH_URL}" hx-target="#ipaddress-sync-content"
                data-draft-command="refresh">
                Refresh</button>
              <button id="help" type="button" data-draft-dialog hx-get="{HELP_URL}" hx-target="#htmx-modal-content"
                hx-sync="#htmx-modal-content:replace">
                Help</button>
              {self.controls}
              <output id="revision">{self.revision}</output>
              {notice}
              <output id="moved">{"moved" if self.moved else "here"}</output>
              <button id="move" type="button" data-draft-command="action" hx-post="{MOVE_URL}" hx-swap="none"
                      hx-confirm="Move IP to the winner?">Move</button>
              <form id="ipaddress-sync-form" method="post" action="{SUBMIT_URL}" hx-post="{SUBMIT_URL}"
                    hx-target="#htmx-modal-content" hx-swap="innerHTML" data-draft-command="draft">
                <input type="hidden" name="csrfmiddlewaretoken" value="csrf-test">
                <noscript><button type="submit" name="review_choices" value="1">Review choices</button></noscript>
                <table id="librenms-ipaddress-table" data-draft-id="{self.draft_id}"
                       data-draft-revision="{self.revision}" data-selection-url="{escape(SELECTION_URL)}"
                       data-choice-url="{escape(CHOICE_URL)}" data-management-url="{escape(MANAGEMENT_URL)}"
                       data-clear-url="{escape(CLEAR_URL)}" data-draft-hidden="{hidden}"
                       data-draft-hidden-rows="{escape(_digest(self.checked - set(ROWS)))}"
                       data-management-evidence="{escape(json.dumps(management))}">
                  <thead><tr><th><input type="checkbox" class="toggle"></th><th>VRF</th><th>Status</th></tr></thead>
                  <tbody>{rows}</tbody>
                </table>
                <button id="sync-selected" type="submit"><span class="spinner spinner-border d-none"></span>Sync</button>
              </form></div>"""

    def body(self, tab="ipaddresses"):
        if self.panes and tab == "cables":
            return f"""{_navigation_loader()}
                <div id="librenms-sync-tabs" data-active-tab="cables">
                  <a id="cables-tab" class="nav-link active" data-sync-nav href="?tab=cables">Cables</a>
                  <a id="ipaddresses-tab" data-sync-nav data-op-link href="?tab=ipaddresses">IP Addresses</a>
                  <form id="cables_filter-form" class="sync-filter-form" hx-get="{FILTER_URL}" hx-trigger="submit"
                        hx-target="#cables-pane" hx-swap="innerHTML" hx-sync="#librenms-sync-nav:queue last">
                    <input name="cables_q" value="eth">
                  </form>
                  <div id="cables-pane">Cables<output id="shown-query">{escape(self.shown_query)}</output></div>
                </div>"""
        return f"""<div id="librenms-merge-banner">{"No address" if self.moved else "Transfer primary IPv4"}</div>
            {_navigation_loader()}
            <div id="librenms-sync-tabs" data-active-tab="ipaddresses" data-server-key="{self.server_key}">
              <a id="cables-tab" data-sync-nav href="?tab=cables">Cables</a>
              <a id="page-2" data-sync-nav data-op-link href="?tab=ipaddresses&amp;ipaddresses_page=2">2</a>
              <input type="checkbox" id="set-primary-ip-toggle-cb"{" checked" if self.primary else ""}>
              <input type="checkbox" id="create-missing-interfaces-toggle-cb" form="ipaddress-sync-form"
                     name="create-missing-interfaces-toggle" value="on">
              <span id="fragment-loader" class="d-none" data-fragment-loader hx-get="{FRAGMENT_URL}"
                    hx-trigger="librenms:load-fragment" hx-target="#ipaddress-sync-content" hx-swap="innerHTML"></span>
              <div id="ipaddresses"><div id="ipaddress-sync-content">{self.content() if self.shows_table else ""}</div></div>
            </div>
            <div id="htmx-modal" class="modal" tabindex="-1"><div class="modal-dialog"><div class="modal-content"
                id="htmx-modal-content"></div></div></div>
            <div id="django-messages" hx-swap-oob="true"></div>"""

    def open(self):
        self.page.goto(f"{PAGE_URL}?tab=ipaddresses")
        self.page.wait_for_function("history.state && history.state.lnmsSync === true")

    def wait_until(self, condition):
        """Let the page run until *condition* holds; the route handlers run while the page waits."""
        for _attempt in range(100):
            if condition():
                return
            self.page.wait_for_timeout(50)
        raise AssertionError("the page did not get there")

    def wait_for_commands(self, count):
        self.wait_until(lambda: len(self.commands) >= count)

    def release(self, kind):
        """Answer the oldest held request of *kind*."""
        index = next(i for i, (held_kind, _route, _answer) in enumerate(self.held) if held_kind == kind)
        _kind, route, answer = self.held.pop(index)
        route.fulfill(**answer)


def _wait_for_htmx(page, element_id):
    """Wait until htmx has bound the element that a swap brought: it binds after the swap settles."""
    page.wait_for_function(
        "id => Boolean(document.getElementById(id)?.['htmx-internal-data']?.listenerInfos)", arg=element_id
    )


def _box(page, key):
    return page.locator(f'tr[data-row-key="{key}"] input[name="select"]')


def _assignments(fields):
    return {key: value["state"] for key, value in json.loads(fields["assignments"]).items()}


def test_clicks_paint_at_once_and_one_batch_carries_them_with_their_tokens(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("selection")

    # Three clicks within the batch time; each checkbox shows its click before any answer.
    painted = page.evaluate(
        """keys => keys.map(key => {
            const box = [...document.querySelectorAll('tr[data-row-key]')]
                .find(row => row.dataset.rowKey === key).querySelector('input[name="select"]');
            box.click();
            return box.checked;
        })""",
        list(ROWS[:3]),
    )
    server.wait_for_commands(1)
    page.wait_for_timeout(300)

    assert painted == [True, True, True]

    ((kind, fields),) = server.commands
    assert kind == "selection"
    assert (fields["draft_id"], fields["expected_revision"]) == ("draft-1", "5")
    assert json.loads(fields["assignments"]) == {key: {"state": "on", "token": f"token-{key}-"} for key in ROWS[:3]}
    assert server.errors == []


def test_one_command_is_in_flight_and_the_next_expects_the_acknowledged_revision(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("selection")

    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    _box(page, ROWS[1]).click()
    page.wait_for_timeout(400)
    assert len(server.commands) == 1
    server.hold.clear()
    server.release("selection")
    server.wait_for_commands(2)

    assert server.commands[1][1]["expected_revision"] == "6"
    assert _assignments(server.commands[1][1]) == {ROWS[1]: "on"}


def test_select_all_and_a_shift_range_set_rows_in_one_batch_each(page):
    server = _DraftServer(page)
    server.open()

    page.check("th input.toggle")
    server.wait_for_commands(1)
    assert _assignments(server.commands[0][1]) == dict.fromkeys(ROWS, "on")
    page.uncheck("th input.toggle")
    server.wait_for_commands(2)
    _box(page, ROWS[0]).click()
    server.wait_for_commands(3)
    _box(page, ROWS[2]).click(modifiers=["Shift"])
    server.wait_for_commands(4)

    assert _assignments(server.commands[3][1]) == {key: "on" for key in ROWS[:3]}
    for key in ROWS[:3]:
        expect(_box(page, key)).to_be_checked()
    expect(_box(page, ROWS[3])).not_to_be_checked()


def _open_vlan_rows(page):
    """Open a page with the VLAN rows and swap it once: htmx parses an answer as if no script ran."""
    server = _DraftServer(page)
    server.rows_html = VLAN_ROWS
    server.open()
    page.click("#page-2")
    page.wait_for_url("**ipaddresses_page=2")
    return server


def test_select_all_skips_a_row_that_offers_no_selection_after_a_swap(page):
    server = _open_vlan_rows(page)
    expect(page.locator('[name="review_choices"]')).to_have_count(0)

    page.check("th input.toggle")
    server.wait_for_commands(1)
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)

    on = {"state": "on", "token": "token"}
    assert json.loads(server.commands[0][1]["assignments"]) == {"290": on, "310": on}
    assert json.loads(server.submits[0]["checked"]) == ["290", "310"]


def test_a_shift_range_skips_a_row_that_offers_no_selection_after_a_swap(page):
    server = _open_vlan_rows(page)

    _box(page, "290").click()
    server.wait_for_commands(1)
    _box(page, "310").click(modifiers=["Shift"])
    server.wait_for_commands(2)

    assert _assignments(server.commands[1][1]) == {"290": "on", "310": "on"}


def test_an_emptied_group_select_shows_its_group_again_and_sends_no_choice(page):
    server = _open_vlan_rows(page)
    page.add_script_tag(path=str(Path(__file__).parent / "vendor" / "tom-select.base.min.js"))
    page.evaluate("new TomSelect(document.querySelector('tr[data-row-key=\"310\"] select'), {})")
    item = page.locator('tr[data-row-key="310"] .ts-control .item')
    expect(item).to_have_attribute("data-value", "global")
    changes = (
        "window.__values = []; document.addEventListener('change', (e) => window.__values.push(e.target.value), true)"
    )
    page.evaluate(changes)

    page.click('tr[data-row-key="310"] .ts-control')
    # TomSelect opens the menu in a focus step after the click, which must end before the key.
    page.wait_for_function(
        """() => {
            const menu = document.querySelector('tr[data-row-key="310"] select').tomselect;
            return menu.isOpen && !menu.ignoreFocus;
        }"""
    )
    page.keyboard.press("Backspace")
    page.wait_for_timeout(300)

    # TomSelect did empty the select, and the page put its group back.
    assert page.evaluate("window.__values") == [""]
    expect(item).to_have_attribute("data-value", "global")
    expect(page.locator('tr[data-row-key="310"] select')).to_have_value("global")
    assert server.commands == []

    # The restored group closed the menu, so the user opens it again.
    expect(page.locator('tr[data-row-key="310"] .ts-dropdown')).to_be_hidden()
    page.click('tr[data-row-key="310"] .ts-control')
    page.click('tr[data-row-key="310"] .ts-dropdown [data-value="group-1"]')
    server.wait_for_commands(1)
    assert (server.commands[0][1]["row"], server.commands[0][1]["value"]) == ("310", "group-1")


def test_a_shift_range_starts_at_the_last_clicked_row_also_after_the_table_was_read_again(page):
    server = _DraftServer(page)
    server.open()
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.click("#page-2")
    page.wait_for_url("**ipaddresses_page=2")

    _box(page, ROWS[2]).click(modifiers=["Shift"])
    server.wait_for_commands(2)

    assert _assignments(server.commands[1][1]) == {key: "on" for key in ROWS[:3]}


def test_a_shift_click_on_another_draft_sets_only_its_row(page):
    server = _DraftServer(page)
    server.open()
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    # The data refresh starts a new draft.
    page.click("#refresh")
    expect(page.locator("#librenms-ipaddress-table")).to_have_attribute("data-draft-id", "draft-1+")

    _box(page, ROWS[2]).click(modifiers=["Shift"])
    server.wait_for_commands(2)

    assert _assignments(server.commands[1][1]) == {ROWS[2]: "on"}


def test_flush_resolves_with_the_last_acknowledged_revision(page):
    server = _DraftServer(page)
    server.open()

    _box(page, ROWS[0]).click()
    revision = page.evaluate("librenmsSyncDraft.flush()")

    assert revision == 6
    assert len(server.commands) == 1


def test_a_navigation_sends_the_batch_first_and_then_reads_the_page(page):
    server = _DraftServer(page)
    server.open()
    order = []
    page.on(
        "request",
        lambda request: order.append(request.url) if request.method == "POST" or "tab=cables" in request.url else None,
    )

    _box(page, ROWS[0]).click()
    page.click("#cables-tab")
    page.wait_for_url(f"{PAGE_URL}?tab=cables")

    assert order == [SELECTION_URL, f"{PAGE_URL}?tab=cables"]
    expect(_box(page, ROWS[0])).to_be_checked()


def test_a_conflict_drops_the_unsent_input_and_shows_the_draft_again(page):
    server = _DraftServer(page)
    server.open()
    server.change_elsewhere()

    _box(page, ROWS[0]).click()
    # The unsent input is dropped, so the page may read the draft again: flush resolves.
    settled = page.evaluate("librenmsSyncDraft.flush().then(() => 'resolved', () => 'rejected')")

    assert settled == "resolved"
    expect(page.locator('[data-draft-notice="conflict"]')).to_be_visible()
    expect(page.locator("#revision")).to_have_text("6")
    expect(_box(page, ROWS[0])).not_to_be_checked()
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)
    assert server.commands[1][1]["expected_revision"] == "6"


def test_a_failed_write_keeps_the_input_and_holds_navigation_until_a_retry_succeeds(page):
    server = _DraftServer(page)
    server.open()
    server.answers["selection"] = [500, 500]

    _box(page, ROWS[0]).click()
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    # The navigation tries the write again first, and the second failure keeps the page where it is.
    page.click("#cables-tab")
    server.wait_for_commands(2)
    page.wait_for_timeout(300)

    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    assert server.reads == []
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    page.click('[data-draft-notice="failed"] button')
    server.wait_for_commands(3)
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    assert _assignments(server.commands[2][1]) == {ROWS[0]: "on"}
    assert server.checked == {ROWS[0]}
    page.click("#cables-tab")
    page.wait_for_url(f"{PAGE_URL}?tab=cables")


def test_a_vrf_choice_is_a_command_and_the_row_is_read_again(page):
    server = _DraftServer(page)
    server.open()
    rendered = page.locator(f'tr[data-row-key="{ROWS[1]}"]').get_attribute("data-rendered")

    page.select_option(f'tr[data-row-key="{ROWS[1]}"] select', "9")

    row = page.locator(f'tr[data-row-key="{ROWS[1]}"]')
    expect(row).not_to_have_attribute("data-rendered", rendered)
    expect(row.locator("select")).to_have_value("9")
    ((kind, fields),) = server.commands
    assert json.loads(fields.pop("shown")) == list(ROWS)
    assert (kind, fields) == (
        "choice",
        {"draft_id": "draft-1", "expected_revision": "5", "row": ROWS[1], "value": "9"},
    )
    assert server.reads == [f"{ROW_URL}?key={ROWS[1]}"]


def test_a_row_read_answer_after_a_later_input_is_dropped_and_the_row_is_read_again(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("row")
    page.select_option(f'tr[data-row-key="{ROWS[1]}"] select', "5")
    server.wait_until(lambda: server.held)
    rendered = page.locator(f'tr[data-row-key="{ROWS[1]}"]').get_attribute("data-rendered")

    _box(page, ROWS[2]).click()
    server.release("row")
    page.wait_for_timeout(300)
    assert page.locator(f'tr[data-row-key="{ROWS[1]}"]').get_attribute("data-rendered") == rendered
    server.hold.clear()
    while server.held:
        server.release("row")

    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"]')).not_to_have_attribute("data-rendered", rendered)
    expect(_box(page, ROWS[2])).to_be_checked()
    assert [kind for kind, _fields in server.commands] == ["choice", "selection"]
    assert len(server.reads) == 2


def test_the_sync_submit_waits_for_the_batch_and_names_the_acknowledged_revision(page):
    server = _DraftServer(page)
    server.open()

    _box(page, ROWS[0]).click()
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)

    assert [kind for kind, _fields in server.commands] == ["selection"]
    assert (server.submits[0]["draft_id"], server.submits[0]["expected_revision"]) == ("draft-1", "6")


def test_a_submit_whose_input_is_not_saved_is_not_sent_and_its_button_works_again(page):
    server = _DraftServer(page)
    server.open()
    server.answers["selection"] = [500]

    _box(page, ROWS[0]).click()
    page.click("#sync-selected")

    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    expect(page.locator("#sync-selected")).to_be_enabled()
    page.wait_for_timeout(300)
    assert server.submits == []


def test_set_primary_ip_is_a_command_and_the_page_is_read_again(page):
    server = _DraftServer(page)
    server.open()

    page.check("#set-primary-ip-toggle-cb")

    expect(page.locator("#revision")).to_have_text("6")
    ((kind, fields),) = server.commands
    assert kind == "management"
    assert (fields["draft_id"], fields["expected_revision"], fields["selected"]) == ("draft-1", "5", "on")
    assert server.reads == [f"{PAGE_URL}?tab=ipaddresses"]
    # The page read again shows the management row as the command left it, on and then off.
    expect(_box(page, MANAGEMENT_ROW)).to_be_checked()
    page.uncheck("#set-primary-ip-toggle-cb")
    expect(page.locator("#revision")).to_have_text("7")
    assert server.commands[1][1]["selected"] == "off"
    expect(_box(page, MANAGEMENT_ROW)).not_to_be_checked()


def test_the_unload_prompt_asks_only_while_a_command_is_unanswered(page):
    server = _DraftServer(page)
    server.open()
    prompt = """() => {
        const event = new Event('beforeunload', {cancelable: true});
        window.dispatchEvent(event);
        return event.defaultPrevented;
    }"""
    server.hold.add("selection")

    assert page.evaluate(prompt) is False
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    assert page.evaluate(prompt) is True
    server.release("selection")
    page.wait_for_function(f"() => !({prompt})()")


def test_the_unload_beacon_carries_the_unsent_rows_with_the_csrf_token(page):
    server = _DraftServer(page)
    server.open()

    _box(page, ROWS[3]).click()
    # The page leaves before the batch time ends.
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
    server.wait_for_commands(1)
    page.wait_for_timeout(300)

    ((kind, fields),) = server.commands
    assert kind == "selection"
    assert fields["csrfmiddlewaretoken"] == "csrf-test"
    assert (fields["draft_id"], fields["expected_revision"]) == ("draft-1", "5")
    assert _assignments(fields) == {ROWS[3]: "on"}


def test_a_row_action_names_the_draft_revision_and_the_evidence_of_its_row(page):
    server = _DraftServer(page)
    server.open()

    page.locator(f'tr[data-row-key="{ROWS[1]}"] button[name="sync_one"]').click()
    server.wait_until(lambda: server.submits)

    (fields,) = server.submits
    assert (fields["sync_one"], fields["draft_id"], fields["expected_revision"]) == (ROWS[1], "draft-1", "5")
    assert fields["evidence"] == f"token-{ROWS[1]}-"


def test_no_row_action_goes_while_the_page_waits_for_the_draft_of_another_window(page):
    server = _DraftServer(page)
    server.open()
    server.change_elsewhere()
    server.hold.add("page")

    _box(page, ROWS[0]).click()
    expect(page.locator('[data-draft-notice="conflict"]')).to_be_visible()
    page.locator(f'tr[data-row-key="{ROWS[1]}"] button[name="sync_one"]').click()
    page.wait_for_timeout(300)

    assert server.submits == []
    server.hold.clear()
    server.release("page")
    expect(page.locator("#revision")).to_have_text("6")
    page.locator(f'tr[data-row-key="{ROWS[1]}"] button[name="sync_one"]').click()
    server.wait_until(lambda: server.submits)
    assert server.submits[0]["expected_revision"] == "6"


def test_input_during_a_bulk_submit_waits_for_the_claim_and_takes_its_revision(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    _box(page, ROWS[0]).click()

    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    _box(page, ROWS[2]).click()
    page.wait_for_timeout(400)
    assert [kind for kind, _fields in server.commands] == ["selection"]
    server.hold.clear()
    server.release("submit")
    server.wait_for_commands(2)

    # The claim took revision 7; the click during the submit goes with it, and nothing conflicts.
    assert server.commands[1][1]["expected_revision"] == "7"
    assert _assignments(server.commands[1][1]) == {ROWS[2]: "on"}
    page.wait_for_timeout(300)
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    assert server.checked == {ROWS[2]}


def test_a_tab_fragment_read_before_a_later_input_does_not_replace_the_table(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("fragment")
    page.evaluate("document.getElementById('fragment-loader').dispatchEvent(new CustomEvent('librenms:load-fragment'))")
    server.wait_until(lambda: server.held)
    rendered = page.locator(f'tr[data-row-key="{ROWS[0]}"]').get_attribute("data-rendered")

    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.wait_for_timeout(200)
    server.hold.clear()
    server.release("fragment")

    # The stale fragment does not replace the row; the page reads the tab again, which shows the click.
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text("6")
    expect(_box(page, ROWS[0])).to_be_checked()
    assert page.locator(f'tr[data-row-key="{ROWS[0]}"]').get_attribute("data-rendered") != rendered
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)
    assert server.commands[1][1]["expected_revision"] == "6"


def test_a_refresh_answer_before_a_later_input_reads_the_tab_again(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("refresh")
    page.click("#refresh")
    server.wait_until(lambda: server.held)

    _box(page, ROWS[0]).click()
    page.wait_for_timeout(300)
    # The refresh is the command in flight, so the click waits for it.
    assert server.commands == []
    server.hold.clear()
    server.release("refresh")

    # The click went to the replaced draft and conflicts; the page shows the new draft.
    server.wait_for_commands(1)
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#librenms-ipaddress-table")).to_have_attribute("data-draft-id", "draft-1+")
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)
    assert (server.commands[1][1]["draft_id"], server.commands[1][1]["expected_revision"]) == ("draft-1+", "0")


def _prompts_on_unload(page):
    return page.evaluate(
        """() => {
            const event = new Event('beforeunload', {cancelable: true});
            window.dispatchEvent(event);
            return event.defaultPrevented;
        }"""
    )


def test_the_unload_prompt_asks_for_unsent_rows_also_after_a_failed_write(page):
    server = _DraftServer(page)
    server.open()
    server.answers["selection"] = [500]

    # Within the batch time the click is not sent yet.
    assert page.evaluate(
        """() => {
            [...document.querySelectorAll('tr[data-row-key]')][0].querySelector('input[name="select"]').click();
            const event = new Event('beforeunload', {cancelable: true});
            window.dispatchEvent(event);
            return event.defaultPrevented;
        }"""
    )
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()

    assert _prompts_on_unload(page) is True


def test_a_tab_click_after_a_waiting_filter_wins(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)

    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    page.click("#cables-tab")
    server.hold.clear()
    server.release("selection")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    page.wait_for_timeout(300)
    assert not any(url.startswith(FILTER_URL) for url in server.reads)
    assert page.url == f"{PAGE_URL}?tab=cables"


def test_a_command_answer_while_a_tab_click_waits_keeps_the_tab_history_entry(page):
    server = _DraftServer(page)
    server.open()
    entries = page.evaluate("history.length")
    server.hold.add("management")
    page.check("#set-primary-ip-toggle-cb")
    server.wait_for_commands(1)

    page.click("#cables-tab")
    server.hold.clear()
    server.release("management")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    page.wait_for_timeout(300)
    assert page.evaluate("history.length") == entries + 1
    assert [url for url in server.reads if url.startswith(PAGE_URL)] == [f"{PAGE_URL}?tab=cables"]
    page.go_back()
    page.wait_for_url(f"{PAGE_URL}?tab=ipaddresses")


def test_a_submit_answer_without_a_revision_reads_the_tab_before_any_more_input(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    server.changed_during_submit = True
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    _box(page, ROWS[1]).click()
    server.hold.clear()
    server.release("submit")

    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text("7")
    page.wait_for_timeout(300)
    assert server.commands == []
    # The tick is lost, and the page says so.
    expect(page.locator("#librenms-draft-notice")).to_be_visible()


def test_a_conflict_while_a_tab_click_waits_makes_the_tab_click_the_read_of_the_changed_draft(page):
    server = _DraftServer(page)
    server.open()
    server.change_elsewhere()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)

    page.click("#cables-tab")
    server.hold.clear()
    server.release("selection")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator('[data-draft-notice="conflict"]')).to_be_visible()
    expect(page.locator("#revision")).to_have_text("6")
    page.wait_for_timeout(300)
    assert [url for url in server.reads if url.startswith(PAGE_URL)] == [f"{PAGE_URL}?tab=cables"]
    # The page takes input again, on the draft that it shows now.
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)
    assert server.commands[1][1]["expected_revision"] == "6"


def test_a_tab_click_wins_over_a_filter_that_htmx_queued_behind_a_running_filter(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("filter")
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    server.wait_until(lambda: server.held)
    page.evaluate(
        """() => {
            document.getElementById('filter-q').value = '198.18.0';
            document.getElementById('ipaddresses_filter-form').requestSubmit();
        }"""
    )
    page.wait_for_timeout(200)
    # htmx queues the second filter behind the first one on the navigation loader.
    assert len([url for url in server.reads if url.startswith(FILTER_URL)]) == 1
    server.hold.clear()

    page.click("#cables-tab")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    page.wait_for_timeout(500)
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert len([url for url in server.reads if url.startswith(FILTER_URL)]) == 1
    assert server.errors == []


def test_a_row_cleared_after_a_command_is_sent_after_that_command(page):
    server = _DraftServer(page)
    server.open()
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    server.hold.add("selection")
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)

    # While the second batch waits for its answer: Set Primary IP, then the first row is cleared.
    page.check("#set-primary-ip-toggle-cb")
    _box(page, ROWS[0]).click()
    server.hold.clear()
    server.release("selection")
    server.wait_for_commands(4)

    assert [kind for kind, _fields in server.commands] == ["selection", "selection", "management", "selection"]
    assert _assignments(server.commands[3][1]) == {ROWS[0]: "none"}
    assert server.commands[3][1]["expected_revision"] == "8"


def test_a_queued_filter_whose_form_left_the_page_does_not_hold_back_the_read_of_the_results(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("filter")
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    server.wait_until(lambda: server.held)
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    page.evaluate("document.getElementById('ipaddresses_filter-form').remove()")

    page.check("#set-primary-ip-toggle-cb")

    # The command asks for the results again; the queued filter will never go, so the page reads them itself.
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text("6")


def test_a_filter_that_another_script_cancels_does_not_hold_back_the_read_of_the_results(page):
    server = _DraftServer(page)
    server.open()
    page.evaluate(
        """() => document.addEventListener('htmx:configRequest', (event) => {
            if (event.detail.elt.matches('.sync-filter-form')) event.preventDefault();
        })"""
    )
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    page.wait_for_timeout(200)
    assert server.reads == []

    page.check("#set-primary-ip-toggle-cb")

    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text("6")


def test_a_click_on_a_table_that_a_navigation_just_inserted_is_saved(page):
    server = _DraftServer(page)
    server.shows_table = False
    server.open()
    server.shows_table = True
    # The click comes after htmx inserted the new table and before htmx settled it.
    page.evaluate(
        """() => {
            document.addEventListener('htmx:afterSettle', () => { window.__settled = true; });
            document.addEventListener('htmx:afterSwap', () => setTimeout(() => {
                const box = document.querySelector('tr[data-row-key] input[name="select"]');
                if (!box || window.__clicked !== undefined) return;
                window.__clicked = !window.__settled;
                box.click();
            }, 0));
        }"""
    )

    page.click("#cables-tab")

    page.wait_for_function("window.__clicked !== undefined")
    assert page.evaluate("window.__clicked") is True
    server.wait_for_commands(1)
    assert _assignments(server.commands[0][1]) == {ROWS[0]: "on"}
    assert server.commands[0][1]["draft_id"] == "draft-1"
    assert server.checked == {ROWS[0]}


def test_a_click_on_a_table_whose_draft_the_writer_did_not_take_reads_the_tab_and_says_so(page):
    server = _DraftServer(page)
    server.open()
    # A copy of the table that no READ installed, so the writer did not take it.
    page.evaluate(
        """() => {
            const content = document.getElementById('ipaddress-sync-content');
            content.innerHTML = content.innerHTML;
        }"""
    )

    _box(page, ROWS[0]).click()

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text("5")
    expect(_box(page, ROWS[0])).not_to_be_checked()
    page.wait_for_timeout(300)
    assert server.commands == []


def test_a_page_that_back_restores_from_the_cache_reads_the_draft_again(bfcache_page):
    page = bfcache_page
    server = _DraftServer(page)
    server.open()
    other_page = "https://plugin.example.com/dcim/devices/1/"
    page.route(other_page, lambda route: route.fulfill(status=200, content_type="text/html", body="<p>Device</p>"))
    page.evaluate("window.__kept = true")
    page.goto(other_page)
    # Another window selects a row while this page is in the cache.
    server.checked.add(ROWS[2])
    server.change_elsewhere()

    page.go_back(wait_until="commit")

    # The browser restored the document itself, not a new load of it.
    page.wait_for_function("window.__kept === true")
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text("6")
    expect(_box(page, ROWS[2])).to_be_checked()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"


def test_a_choice_made_before_a_row_settles_is_kept_for_the_next_choice(page):
    server = _DraftServer(page)
    server.open()
    row = f'tr[data-row-key="{ROWS[1]}"]'
    server.hold.add("row")
    page.select_option(f"{row} select", "5")
    server.wait_until(lambda: server.held)
    # Choose Red right after htmx inserts the row read of Blue, before htmx settles it; its answer waits.
    page.evaluate(
        """key => {
            document.addEventListener('htmx:afterSettle', () => { window.__settled = true; }, { once: true });
            document.addEventListener('htmx:afterSwap', () => setTimeout(() => {
                window.__choseBeforeSettle = !window.__settled;
                const select = [...document.querySelectorAll('tr[data-row-key]')]
                    .find(row => row.dataset.rowKey === key).querySelector('select');
                select.value = '9';
                select.dispatchEvent(new Event('change', { bubbles: true }));
            }, 0), { once: true });
        }""",
        ROWS[1],
    )
    server.hold = {"choice"}
    server.release("row")
    server.wait_for_commands(2)
    page.wait_for_function("window.__settled === true")
    assert page.evaluate("window.__choseBeforeSettle") is True

    # Back to Blue while the Red command waits for its answer.
    page.select_option(f"{row} select", "5")
    server.hold.clear()
    server.release("choice")

    server.wait_for_commands(3)
    assert [fields["value"] for _kind, fields in server.commands] == ["5", "9", "5"]
    expect(page.locator(f"{row} select")).to_have_value("5")
    assert server.vrfs[ROWS[1]] == "5"


def test_set_primary_ip_sends_the_shown_evidence_and_a_submit_before_the_next_read_takes_its_revision(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("page")

    page.check("#set-primary-ip-toggle-cb")
    server.wait_for_commands(1)
    # The page reads the tab after the command; that read waits, and the user submits meanwhile.
    server.wait_until(lambda: server.held)
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)

    ((kind, fields),) = server.commands
    assert kind == "management"
    # A shown row gives the token that the row shows; a row that no page shows gives the table's token.
    assert json.loads(fields["evidence"]) == {
        MANAGEMENT_ROW: f"token-{MANAGEMENT_ROW}-",
        OFF_PAGE_MANAGEMENT_ROW: f"token-{OFF_PAGE_MANAGEMENT_ROW}-",
    }
    assert server.submits[0]["expected_revision"] == "6"
    assert server.errors == []


def test_a_navigation_answer_from_before_a_bulk_submit_does_not_bring_back_the_claimed_rows(page):
    server = _DraftServer(page)
    server.open()
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.wait_for_function("librenmsSyncDraft.flush().then(revision => revision === 6)")
    # The server renders the tab click with the row selected, and its answer waits.
    server.hold.add("page")
    page.click("#cables-tab")
    server.wait_until(lambda: server.held)

    # The form is still on the page: the bulk submit claims the row and answers with the next revision.
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    page.wait_for_function("librenmsSyncDraft.flush().then(revision => revision === 7)")
    page.evaluate(
        """() => {
            window.__shown = [];
            document.addEventListener('htmx:afterSwap', () => {
                window.__shown.push(document.querySelector('#librenms-ipaddress-table')?.dataset.draftRevision);
            });
        }"""
    )
    server.hold.clear()
    server.release("page")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator("#revision")).to_have_text("7")
    # The answer from before the claim is never shown; the tab is read again after the claim.
    assert set(page.evaluate("window.__shown")) == {"7"}
    expect(_box(page, ROWS[0])).not_to_be_checked()
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)
    assert server.commands[1][1]["expected_revision"] == "7"
    page.wait_for_timeout(300)
    assert server.checked == {ROWS[1]}
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def test_a_table_of_an_older_revision_does_not_take_the_writer_back(page):
    server = _DraftServer(page)
    server.open()
    _box(page, ROWS[0]).click()
    page.wait_for_function("librenmsSyncDraft.flush().then(revision => revision === 6)")
    older = server.content().replace('data-draft-revision="6"', 'data-draft-revision="5"')
    page.route(FRAGMENT_URL, lambda route: route.fulfill(status=200, content_type="text/html", body=older))

    page.evaluate("document.getElementById('fragment-loader').dispatchEvent(new CustomEvent('librenms:load-fragment'))")

    # The page reads the tab again, and the next input names the revision that the writer had.
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#librenms-ipaddress-table")).to_have_attribute("data-draft-revision", "6")
    _box(page, ROWS[1]).click()
    server.wait_for_commands(2)
    assert server.commands[1][1]["expected_revision"] == "6"
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def _row_action(page, key):
    page.locator(f'tr[data-row-key="{key}"] button[name="sync_one"]').click()


def test_a_row_action_answer_after_a_newer_navigation_does_not_take_the_page_back(page):
    server = _DraftServer(page)
    server.open()
    page.evaluate("window.__sameDocument = true")
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    server.wait_until(lambda: server.submits)

    page.click("#cables-tab")
    server.hold.clear()
    server.release("submit")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] td[data-col="status"]')).to_have_text("Synced")
    page.wait_for_timeout(300)
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert page.evaluate("window.__sameDocument") is True
    expect(page.locator("#django-messages .toast")).to_have_count(1)


def test_a_navigation_during_a_row_action_waits_for_it_and_reads_the_tab_after_it(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    server.wait_until(lambda: server.submits)

    page.click("#cables-tab")
    page.wait_for_timeout(300)
    # The row action is the writer's command in flight, so the navigation waits for it.
    assert not any(url.startswith(PAGE_URL) for url in server.reads)
    server.hold.clear()
    server.release("submit")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] td[data-col="status"]')).to_have_text("Synced")
    page.wait_for_timeout(300)
    assert [url for url in server.reads if url.startswith(PAGE_URL)] == [f"{PAGE_URL}?tab=cables"]


def test_a_read_sent_before_a_row_action_is_read_again_after_it(page):
    server = _DraftServer(page)
    server.open()
    # The server renders the tab click before the row action, and its answer waits.
    server.hold.add("page")
    page.click("#cables-tab")
    server.wait_until(lambda: server.held)

    _row_action(page, ROWS[1])
    server.wait_until(lambda: server.submits)
    page.wait_for_function("librenmsSyncDraft.flush().then(() => true)")
    server.hold.clear()
    server.release("page")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] td[data-col="status"]')).to_have_text("Synced")


def test_a_confirmation_in_the_dialog_closes_it_and_reads_the_tab_again(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()

    page.evaluate(
        """() => document.addEventListener('htmx:afterSettle', (event) => {
            if (event.target.id === 'htmx-modal-content') window.__dialogSettled = true;
        })"""
    )

    page.click("#confirm-change")

    # htmx settles the target of the form after the answer closed the dialog.
    page.wait_for_function("window.__dialogSettled === true")
    expect(page.locator("#htmx-modal")).to_be_hidden()
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] td[data-col="status"]')).to_have_text("Synced")
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    assert server.errors == []


def _focus(page):
    """Return the row key and the name of the focused control, or its ID outside the rows."""
    return page.evaluate(
        """() => {
            const control = document.activeElement;
            const row = control.closest('tr[data-row-key]');
            return row ? [row.dataset.rowKey, control.name] : control.id;
        }"""
    )


def _open_confirmation(page):
    """Open the dialog that confirms the change of a row, and return its server."""
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    return server


def test_a_second_press_of_confirm_posts_once_and_says_nothing(page):
    server = _open_confirmation(page)
    server.hold.add("submit")

    page.locator("#confirm-change").dblclick()
    server.wait_until(lambda: server.held)
    confirm = page.query_selector("#confirm-change")
    server.hold.clear()
    server.release("submit")

    expect(page.locator("#htmx-modal")).to_be_hidden()
    # A dialog that fades out still takes a press.
    confirm.evaluate("button => button.click()")
    page.wait_for_timeout(200)
    assert [fields.get("force_conflict") for fields in server.submits] == [None, ROWS[1]]
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    assert server.errors == []


def test_a_confirmation_takes_no_input_from_its_press_until_its_answer(page):
    server = _open_confirmation(page)
    server.hold.add("submit")
    choice, confirm = page.locator('[name="force_conflict"]'), page.locator("#confirm-change")

    confirm.click()
    server.wait_until(lambda: server.held)

    expect(confirm).to_be_disabled()
    expect(choice).to_be_disabled()
    expect(page.locator("#cancel-change")).to_be_enabled()
    # The focus stays in the dialog, so its keys still work.
    page.wait_for_timeout(100)
    assert page.evaluate("document.activeElement.id") == "htmx-modal"
    # The server asks for a check: the dialog stays open, and the user can answer.
    _kind, route, _answer = server.held.pop()
    route.fulfill(status=200, body=MESSAGES, headers={"HX-Reswap": "none"})
    expect(confirm).to_be_enabled()
    expect(choice).to_be_enabled()
    server.hold.clear()
    confirm.click()
    expect(page.locator("#htmx-modal")).to_be_hidden()
    assert [fields.get("force_conflict") for fields in server.submits] == [None, ROWS[1], ROWS[1]]


def test_a_row_action_waits_until_the_page_shows_the_row_with_its_new_choice(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("choice")
    row = page.locator(f'tr[data-row-key="{ROWS[1]}"]')
    row.locator("select").select_option("5")
    server.wait_until(lambda: server.held)

    row.locator('[name="sync_one"]').click()

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    server.hold.clear()
    server.release("choice")
    expect(row).to_have_attribute("data-evidence", f"token-{ROWS[1]}-5")
    assert server.submits == []
    row.locator('[name="sync_one"]').click()
    server.wait_until(lambda: server.submits)
    assert server.submits[0]["evidence"] == f"token-{ROWS[1]}-5"


@pytest.mark.parametrize("rows", [None, VLAN_ROWS], ids=["ip", "vlan"])
def test_the_sync_button_works_again_after_a_refused_submit(page, rows):
    server = _DraftServer(page)
    server.rows_html = rows
    server.open()
    server.answers["choice"] = [400]
    server.hold.add("page")
    page.locator("select[data-draft-choice]").first.select_option(index=1)
    expect(page.locator("#librenms-draft-notice")).to_be_visible()

    # The page still shows what the server refused, so the submit does not go.
    page.click("#sync-selected")

    expect(page.locator("#sync-selected .spinner")).to_be_hidden()
    expect(page.locator("#sync-selected")).to_be_enabled()
    assert server.submits == []


def test_a_refused_row_action_leaves_the_sync_button_enabled(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("choice")
    page.locator(f'tr[data-row-key="{ROWS[1]}"] select').select_option("5")
    server.wait_until(lambda: server.held)

    page.locator(f'tr[data-row-key="{ROWS[1]}"] [name="sync_one"]').click()

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    expect(page.locator("#sync-selected .spinner")).to_be_hidden()
    expect(page.locator("#sync-selected")).to_be_enabled()


def test_an_error_page_in_place_of_a_dialog_shows_no_html_source(page):
    server = _DraftServer(page)
    server.open()
    body = "<!doctype html><html><body><h1>Page Not Found</h1></body></html>"
    page.route(HELP_URL, lambda route: route.fulfill(status=404, content_type="text/html", body=body))

    page.click("#help")

    alert = page.locator("#htmx-modal .alert")
    expect(alert).to_contain_text("404")
    assert "<" not in alert.inner_text()


def test_back_closes_the_dialog_before_it_shows_the_page_and_the_focus_returns_to_the_row(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    page.click("#page-2")
    page.wait_for_url("**ipaddresses_page=2")
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    server.hold.add("page")

    page.go_back()
    server.wait_until(lambda: server.held)

    # The page of the entry has not come yet, and the dialog of the left page is gone.
    expect(page.locator("#htmx-modal")).to_be_hidden()
    server.release("page")
    expect(page.locator("#shown-query")).to_have_text("tab=ipaddresses")
    page.wait_for_function("document.activeElement !== document.body")
    assert _focus(page) == [ROWS[1], "sync_one"]
    assert server.errors == []


def test_a_dialog_opens_after_the_writes_before_it_also_when_its_button_was_replaced(page):
    server = _DraftServer(page)
    server.open()
    server.hold |= {"selection", "help"}
    _box(page, ROWS[0]).check()
    page.click("#help")
    server.wait_for_commands(1)
    assert [kind for kind, _route, _answer in server.held] == ["selection"]
    server.release("selection")
    server.wait_until(lambda: server.held)
    row = page.locator(f'tr[data-row-key="{ROWS[1]}"]')
    rendered = row.get_attribute("data-rendered")
    page.evaluate("document.body.dispatchEvent(new CustomEvent('lnms-results-stale', {bubbles: true}))")
    expect(row).not_to_have_attribute("data-rendered", rendered)

    server.release("help")

    expect(page.locator("#htmx-modal")).to_contain_text("Help")
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    assert server.errors == []


DIALOGS_URL = "https://plugin.example.com/plugins/librenms_plugin/dialogs/"


def _interface_dialog_openers():
    """Return the production buttons that open the dialogs of the Interfaces tab, by the name of their dialog."""
    template = Path(__file__).parents[2] / "templates" / "netbox_librenms_plugin" / "_interface_sync_content.html"
    buttons = {}
    for tag in re.findall(r'<button[^>]*hx-target="#htmx-modal-content"[^>]*>', template.read_text()):
        tag = re.sub(r'hx-get="{%.*?%}"', f'hx-get="{DIALOGS_URL}{len(buttons)}/"', tag)
        tag = re.sub(r"{%.*?%}", "", re.sub(r'( id| class)="[^"]*"| disabled', "", tag))
        buttons[str(len(buttons))] = tag.replace("<button", f'<button id="opener-{len(buttons)}"') + "Open</button>"
    return buttons


@pytest.mark.parametrize("order", ["the first answers last", "the first answers first"])
def test_the_last_of_two_opened_dialogs_shows(page, order):
    server = _DraftServer(page)
    openers = _interface_dialog_openers()
    server.controls = "".join(openers.values())
    held = {}
    page.route(f"{DIALOGS_URL}**", lambda route: held.setdefault(route.request.url.rsplit("/", 2)[1], route))
    server.open()

    def answer(name):
        try:
            held.pop(name).fulfill(content_type="text/html", body=f'<div class="modal-body">Dialog {name}</div>')
        except Error:
            # The page ended this request.
            pass

    assert len(openers) >= 3
    names = list(openers)
    for first, last in zip(names, names[1:] + names[:1], strict=True):
        page.click(f"#opener-{first}")
        server.wait_until(lambda name=first: name in held)
        page.click(f"#opener-{last}")
        server.wait_until(lambda name=last: name in held)
        for name in (last, first) if order == "the first answers last" else (first, last):
            answer(name)
        page.wait_for_timeout(200)

        expect(page.locator("#htmx-modal .modal-body")).to_have_text(f"Dialog {last}")
        page.evaluate("closeHtmxModal()")
        expect(page.locator("#htmx-modal")).to_be_hidden()
    assert server.errors == []


@pytest.mark.parametrize("opens_another", [True, False])
def test_the_answer_of_a_delete_closes_only_its_own_dialog(page, opens_another):
    server = _DraftServer(page)
    server.controls = _interface_dialog_openers()["0"]
    page.route(
        f"{DIALOGS_URL}**",
        lambda route: route.fulfill(
            content_type="text/html",
            body="""<input type="checkbox" class="netbox-interface-checkbox" value="7" checked>
                <button id="cancel-delete" type="button" data-bs-dismiss="modal">Cancel</button>
                <button id="confirm-delete-interfaces" type="button">Delete</button>""",
        ),
    )
    held = []
    page.route("**/delete-netbox-interfaces/", lambda route: held.append(route))
    server.open()
    page.click("#opener-0")
    page.click("#confirm-delete-interfaces")
    server.wait_until(lambda: held)
    if opens_another:
        page.click("#cancel-delete")
        page.click("#help")
        expect(page.locator("#htmx-modal.show")).to_contain_text("Help")

    held[0].fulfill(json={"status": "success"})
    if opens_another:
        page.wait_for_timeout(300)
        expect(page.locator("#htmx-modal.show")).to_contain_text("Help")
    else:
        expect(page.locator("#htmx-modal")).to_be_hidden()
    assert server.errors == []


@pytest.mark.parametrize("last", ["report", "help"])
def test_a_late_report_or_dialog_does_not_replace_the_one_that_the_user_opened_last(page, last):
    server = _DraftServer(page)
    server.controls = """<button id="report" type="button" class="vc-report-btn" data-report-url="/report/"
        data-module-id="3" data-selected-device-id="1">Report</button>"""
    reports = []
    page.route("**/report/**", lambda route: reports.append(route))
    server.open()
    server.hold.add("help")

    def open_report():
        page.click("#report")
        server.wait_until(lambda: reports)

    def open_help():
        page.click("#help")
        server.wait_until(lambda: server.held)

    if last == "help":
        open_report()
        page.evaluate("hideModal(document.getElementById('htmx-modal'))")
        open_help()
        server.release("help")
        expect(page.locator("#htmx-modal .modal-body")).to_have_text("Help")
        reports[0].fulfill(content_type="text/html", body='<div class="modal-body">Report</div>')
    else:
        open_help()
        open_report()
        reports[0].fulfill(content_type="text/html", body='<div class="modal-body">Report</div>')
        expect(page.locator("#htmx-modal .modal-body")).to_have_text("Report")
        try:
            server.release("help")
        except Error:
            # The page ended this request.
            pass
    page.wait_for_timeout(300)

    expect(page.locator("#htmx-modal .modal-body")).to_have_text("Report" if last == "report" else "Help")
    assert server.errors == []


def test_back_during_the_request_of_a_dialog_opens_no_dialog(page):
    server = _DraftServer(page)
    server.open()
    page.click("#page-2")
    page.wait_for_url("**ipaddresses_page=2")
    server.hold.add("help")
    page.click("#help")
    server.wait_until(lambda: server.held)

    page.go_back()
    expect(page.locator("#shown-query")).to_have_text("tab=ipaddresses")
    server.release("help")
    page.wait_for_timeout(300)

    expect(page.locator("#htmx-modal")).to_be_hidden()
    assert server.errors == []


def test_escape_closes_a_dialog_and_the_focus_returns_to_its_button(page):
    server = _DraftServer(page)
    server.open()
    page.click("#help")
    expect(page.locator("#htmx-modal.show")).to_be_visible()

    page.keyboard.press("Escape")

    expect(page.locator("#htmx-modal")).to_be_hidden()
    assert _focus(page) == "help"


def test_back_does_not_wait_for_the_modal_that_netbox_renders_with_the_same_id(page):
    server = _DraftServer(page)
    server.open()
    page.click("#page-2")
    page.wait_for_url("**ipaddresses_page=2")
    page.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<div id=\"htmx-modal\" class=\"modal show\" hidden></div>')"
    )

    page.go_back()

    expect(page.locator("#shown-query")).to_have_text("tab=ipaddresses")
    assert server.errors == []


def test_the_sync_button_works_again_after_the_dialog_of_its_row_is_cancelled(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    page.evaluate("initializeSyncFormSpinners()")
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()

    page.evaluate("closeHtmxModal()")

    expect(page.locator("#sync-selected")).to_be_enabled()
    expect(page.locator("#sync-selected .spinner")).to_be_hidden()


@pytest.mark.parametrize("status", [200, 500])
def test_the_sync_button_stays_disabled_when_a_row_read_ends_during_the_submit(page, status):
    server = _DraftServer(page)
    server.open()
    page.evaluate("initializeSyncFormSpinners()")
    server.hold |= {"row", "submit"}
    page.locator(f'tr[data-row-key="{ROWS[0]}"] select').select_option("5")
    server.wait_until(lambda: server.held)
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    ended = "document.body.addEventListener('htmx:afterRequest', () => { window.__rowReadEnded = true; }, {once: true})"
    page.evaluate(ended)

    if status == 200:
        server.release("row")
    else:
        server.held.pop(0)[1].fulfill(status=status, body="")
    page.wait_for_function("window.__rowReadEnded")

    expect(page.locator("#sync-selected")).to_be_disabled()
    server.release("submit")
    expect(page.locator("#sync-selected")).to_be_enabled()


def test_cancel_in_a_dialog_whose_opener_was_replaced_returns_the_focus_to_the_row(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    row = page.locator(f'tr[data-row-key="{ROWS[1]}"]')
    rendered = row.get_attribute("data-rendered")
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    page.evaluate("document.body.dispatchEvent(new CustomEvent('lnms-results-stale', {bubbles: true}))")
    expect(row).not_to_have_attribute("data-rendered", rendered)

    page.click("#cancel-change")

    expect(page.locator("#htmx-modal")).to_be_hidden()
    assert _focus(page) == [ROWS[1], "sync_one"]


def test_a_page_click_after_a_cancelled_dialog_does_not_focus_the_row_of_the_dialog(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    page.click("#cancel-change")
    assert _focus(page) == [ROWS[1], "sync_one"]

    # The page links of NetBox have no ID, so htmx does not give the focus back to the link after the swap.
    page.evaluate("document.getElementById('page-2').removeAttribute('id')")
    page.click("a[data-op-link]")
    page.wait_for_url("**ipaddresses_page=2")
    _wait_for_htmx(page, "refresh")

    assert _focus(page) == ""


def _leave(page, way):
    """Leave page 2 of the tab by Back, or by a link."""
    if way == "back":
        # The page takes Back at its popstate event, which can come after go_back() returns.
        page.evaluate("window.addEventListener('popstate', () => { window.__wentBack = true; }, {once: true})")
        page.go_back()
        page.wait_for_function("window.__wentBack")
    else:
        page.click("#cables-tab")


def _leave_during_a_row_action(page, way, *, conflict=False):
    """Start a row action on page 2, leave the page before its answer, and return the server that holds the answer."""
    server = _DraftServer(page)
    server.panes = True
    if conflict:
        server.conflicts.add(ROWS[1])
    server.open()
    page.click("#page-2")
    page.wait_for_url("**ipaddresses_page=2")
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    server.wait_until(lambda: server.held)
    _leave(page, way)
    return server


def _expect_page_after(page, way):
    query = "tab=ipaddresses" if way == "back" else "tab=cables"
    expect(page.locator("#shown-query")).to_have_text(query)
    # htmx settles an answer some time after its swap, and a dialog opens then.
    page.wait_for_timeout(200)


@pytest.mark.parametrize("way", ["back", "link"])
def test_an_answer_that_asks_for_a_confirmation_opens_no_dialog_over_another_page(page, way):
    server = _leave_during_a_row_action(page, way, conflict=True)

    server.release("submit")

    _expect_page_after(page, way)
    expect(page.locator("#htmx-modal")).to_be_hidden()
    # The user learns that the sync did not happen, and what else the answer says.
    expect(page.locator('[data-draft-notice="conflict"]')).to_be_visible()
    expect(page.locator("#django-messages .toast")).to_have_count(1)
    assert server.synced == set()
    assert server.errors == []


@pytest.mark.parametrize("way", ["back", "link"])
def test_a_sync_that_opens_no_dialog_asks_for_nothing_after_the_user_left_its_page(page, way):
    server = _leave_during_a_row_action(page, way)
    # A dialog that the user opened on the page meanwhile.
    page.evaluate("showModal(document.getElementById('htmx-modal'))")

    server.release("submit")

    _expect_page_after(page, way)
    expect(page.locator("#django-messages .toast")).to_have_count(1)
    expect(page.locator("[data-draft-notice]")).to_have_count(0)
    expect(page.locator("#htmx-modal.show")).to_have_count(1)
    assert server.synced == {ROWS[1]}
    assert server.errors == []


@pytest.mark.parametrize("way", ["back", "link"])
@pytest.mark.parametrize("answer", ["refused", "failed", "lost"])
def test_an_error_of_an_action_whose_page_the_user_left_opens_no_dialog(page, way, answer):
    server = _leave_during_a_row_action(page, way)

    _kind, route, _answer = server.held.pop()
    if answer == "lost":
        route.abort()
    else:
        status = 409 if answer == "refused" else 500
        route.fulfill(status=status, content_type="text/plain", body=UNDISCLOSED)

    notice = page.locator('[data-draft-notice="conflict"]')
    expect(notice).to_be_visible()
    if answer != "lost":
        expect(notice).to_contain_text(UNDISCLOSED)
    _expect_page_after(page, way)
    expect(page.locator("#htmx-modal")).to_be_hidden()


def test_an_error_of_an_action_on_the_shown_page_opens_the_dialog(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    server.wait_until(lambda: server.held)

    server.held.pop()[1].fulfill(status=409, content_type="text/plain", body=UNDISCLOSED)

    expect(page.locator("#htmx-modal.show")).to_contain_text(UNDISCLOSED)
    expect(page.locator("[data-draft-notice]")).to_have_count(0)


def test_the_focus_returns_to_the_row_also_when_input_replaces_the_read_after_the_dialog(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    server.hold.add("page")
    page.click("#confirm-change")
    server.wait_until(lambda: server.held)
    expect(page.locator("#htmx-modal")).to_be_hidden()
    # The input makes the READ too old, so the page reads the tab again.
    page.evaluate("document.activeElement.blur(); librenmsSyncDraft.bumpInputEpoch()")
    server.release("page")
    server.wait_until(lambda: server.held)

    server.release("page")

    page.wait_for_function("document.activeElement !== document.body")
    assert _focus(page)[0] == ROWS[1]


def test_the_focus_goes_to_the_tab_when_its_page_does_not_show_the_row_of_the_dialog(page):
    server = _DraftServer(page)
    server.panes = True
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    # A tab click under the dialog is not possible for a user, so the history gets the other tab from a script.
    page.evaluate(
        "history.pushState({lnmsSync: true}, '', '?tab=cables'); window.dispatchEvent(new PopStateEvent('popstate'))"
    )

    expect(page.locator("#cables-pane")).to_be_visible()
    page.wait_for_function("document.activeElement !== document.body")

    assert _focus(page) == "cables-tab"


def test_a_tab_read_under_a_dialog_leaves_it_open_and_the_focus_returns_to_the_row_of_the_new_table(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    rendered = page.locator(f'tr[data-row-key="{ROWS[1]}"]').get_attribute("data-rendered")
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()

    page.evaluate("document.body.dispatchEvent(new CustomEvent('lnms-results-stale', {bubbles: true}))")
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"]')).not_to_have_attribute("data-rendered", rendered)

    expect(page.locator("#htmx-modal.show")).to_be_visible()
    page.evaluate("closeHtmxModal()")
    assert _focus(page) == [ROWS[1], "sync_one"]


def test_a_navigation_answer_from_before_a_confirmation_is_read_again_after_it(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal")).to_be_visible()
    # A navigation starts while the dialog is open; the server renders it before the confirmation.
    server.hold.add("page")
    page.evaluate("document.getElementById('cables-tab').click()")
    server.wait_until(lambda: server.held)

    page.click("#confirm-change")
    server.wait_until(lambda: len(server.submits) == 2)
    expect(page.locator("#htmx-modal")).to_be_hidden()
    server.hold.clear()
    server.release("page")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] td[data-col="status"]')).to_have_text("Synced")
    assert server.errors == []


def test_a_confirmation_after_another_tab_came_changes_nothing_in_the_draft_of_that_tab(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    server.hold.add("page")
    page.click("#cables-tab")
    server.wait_until(lambda: server.held)
    # The user syncs a row before the tab of the link comes, and that tab has a draft of its own.
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    server.wait_until(lambda: len(server.held) == 2)
    # The sync that opens the dialog left the draft at revision 7.
    server.held[1][2]["headers"] = {"X-Draft-Revision": "7"}
    server.release("submit")
    expect(page.locator("#htmx-modal")).to_be_visible()
    server.draft_id, server.revision = "draft-of-the-link", 1
    server.hold = {"submit"}
    server.release("page")
    expect(page.locator('table[data-draft-id="draft-of-the-link"]')).to_have_count(1)
    server.reads.clear()

    page.click("#confirm-change")
    server.wait_until(lambda: server.held)
    assert (server.submits[-1]["draft_id"], server.submits[-1]["expected_revision"]) == ("draft-1", "7")
    # The draft of the dialog has a higher revision than the draft of the tab.
    _kind, route, answer = server.held.pop()
    answer["headers"]["X-Draft-Revision"] = "9"
    server.revision = 1
    route.fulfill(**answer)

    expect(page.locator("#htmx-modal")).to_be_hidden()
    page.wait_for_timeout(500)
    assert len(server.reads) == 1
    page.locator(f'tr[data-row-key="{ROWS[0]}"] input').check()
    server.wait_for_commands(1)
    sent = server.commands[0][1]
    assert (sent["draft_id"], sent["expected_revision"]) == ("draft-of-the-link", "1")
    assert server.errors == []


def test_a_navigation_answer_from_before_a_refresh_is_read_again_after_it(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("page")
    page.click("#cables-tab")
    server.wait_until(lambda: server.held)

    page.evaluate("document.getElementById('refresh').click()")
    page.wait_for_function("librenmsSyncDraft.flush().then(() => true)")
    server.hold.clear()
    server.release("page")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator("#librenms-ipaddress-table")).to_have_attribute("data-draft-id", "draft-1+")
    _box(page, ROWS[1]).click()
    server.wait_for_commands(1)
    assert server.commands[0][1]["draft_id"] == "draft-1+"
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def test_a_navigation_that_waits_for_a_move_wins_over_the_move_answer(page):
    server = _DraftServer(page)
    server.open()
    page.evaluate("window.__sameDocument = true")
    server.hold.add("move")
    page.click("#move")
    # The move goes only after the user confirms it.
    page.wait_for_timeout(200)
    assert server.held == []
    page.click("#librenms-confirm-modal [data-confirm-accept]")
    server.wait_until(lambda: server.held)

    server.hold.add("page")
    page.click("#cables-tab")
    page.wait_for_timeout(200)
    server.hold.discard("move")
    server.release("move")
    server.wait_until(lambda: any(kind == "page" for kind, _route, _answer in server.held))
    server.hold.clear()
    server.release("page")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator("#moved")).to_have_text("moved")
    page.wait_for_timeout(300)
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert page.evaluate("window.__sameDocument") is True
    assert server.errors == []


def test_a_move_answer_reads_the_current_page_again_and_a_cancelled_move_sends_nothing(page):
    server = _DraftServer(page)
    server.open()
    page.click("#move")
    page.click("#librenms-confirm-modal [data-bs-dismiss='modal'].btn-secondary")
    page.wait_for_timeout(200)
    assert server.moved is False

    page.click("#move")
    page.click("#librenms-confirm-modal [data-confirm-accept]")

    # The tab that the move answer names is not a URL: the page reads the page it shows, on any tab.
    expect(page.locator("#moved")).to_have_text("moved")
    assert [url for url in server.reads if url.startswith(PAGE_URL)] == [f"{PAGE_URL}?tab=ipaddresses"]
    expect(page.locator("#django-messages .toast")).to_have_count(1)


def _page_reads(server):
    return [url for url in server.reads if url.startswith(PAGE_URL)]


def test_an_action_and_a_navigation_that_wait_for_one_write_run_in_order(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    server.hold.update({"submit", "page"})

    # Both wait for the write: the row action first, then the tab click.
    _row_action(page, ROWS[1])
    page.click("#cables-tab")
    page.wait_for_timeout(200)
    assert server.submits == [] and _page_reads(server) == []
    server.hold.discard("selection")
    server.release("selection")

    server.wait_until(lambda: server.submits)
    page.wait_for_timeout(300)
    # The tab click waits for the answer of the row action.
    assert _page_reads(server) == []
    server.hold.discard("submit")
    server.release("submit")
    server.wait_until(lambda: _page_reads(server))
    server.hold.clear()
    server.release("page")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] td[data-col="status"]')).to_have_text("Synced")
    expect(_box(page, ROWS[0])).to_be_checked()
    assert server.errors == []


def test_two_commands_that_wait_for_one_write_go_one_after_the_other(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    _row_action(page, ROWS[2])
    server.hold.discard("selection")
    server.release("selection")

    server.wait_until(lambda: server.submits)
    # While the first command runs, the second one and a later tab click wait for it.
    page.click("#cables-tab")
    page.wait_for_timeout(300)
    assert [fields["sync_one"] for fields in server.submits] == [ROWS[1]]
    assert _page_reads(server) == []
    server.release("submit")
    server.wait_until(lambda: len(server.submits) == 2)
    assert [fields["sync_one"] for fields in server.submits] == [ROWS[1], ROWS[2]]
    page.wait_for_timeout(300)
    assert _page_reads(server) == []
    server.hold.clear()
    server.release("submit")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    for key in ROWS[1:3]:
        expect(page.locator(f'tr[data-row-key="{key}"] td[data-col="status"]')).to_have_text("Synced")
    assert server.errors == []


def test_a_row_action_that_a_refresh_replaced_while_it_waited_is_refused_and_input_works_again(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("refresh")
    page.click("#refresh")
    server.wait_until(lambda: server.held)
    # A confirmed row action waits for the refresh in flight.
    page.locator(f'tr[data-row-key="{ROWS[2]}"] button[name="create_vrf"]').click()
    page.click("#librenms-confirm-modal [data-confirm-accept]")
    page.wait_for_timeout(200)
    assert server.submits == []

    server.hold.clear()
    server.release("refresh")

    # The refresh replaced the action's form: the page says the action was not sent, and sends nothing.
    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    page.wait_for_timeout(300)
    assert server.submits == []
    expect(page.locator("#librenms-ipaddress-table")).to_have_attribute("data-draft-id", "draft-1+")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    assert (server.commands[0][1]["draft_id"], server.commands[0][1]["expected_revision"]) == ("draft-1+", "0")


@pytest.mark.parametrize("read", ["tab", "row"])
def test_a_row_action_that_a_read_replaced_under_its_question_is_refused(page, read):
    server = _DraftServer(page)
    server.open()
    row = page.locator(f'tr[data-row-key="{ROWS[2]}"]')
    rendered = row.get_attribute("data-rendered")
    row.locator('button[name="create_vrf"]').click()
    expect(page.locator("#librenms-confirm-modal")).to_be_visible()

    if read == "tab":
        page.evaluate("document.dispatchEvent(new CustomEvent('lnms-results-stale'))")
    else:
        row.evaluate("row => row.dispatchEvent(new CustomEvent('librenms:row-read'))")
    expect(row).not_to_have_attribute("data-rendered", rendered)
    page.click("#librenms-confirm-modal [data-confirm-accept]")

    # The button that the user confirmed is gone: the page says that the action was not sent.
    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    expect(page.locator("#librenms-confirm-modal")).to_be_hidden()
    assert server.submits == []
    assert server.errors == []


def _digest(row_keys):
    """Return what this server gives for a set of hidden rows; the page only compares it."""
    return f"rows {sorted(row_keys)}"


def _hidden_notice(page):
    return page.locator("[data-hidden-selection]")


def test_clear_empties_the_hidden_selection_and_reads_no_tab(page):
    server = _DraftServer(page)
    server.checked = {ROWS[0], OFF_PAGE_MANAGEMENT_ROW, "198.18.0.8/24"}
    server.open()
    expect(_hidden_notice(page)).to_have_text("2 rows Clear", use_inner_text=True)

    page.click("[data-clear-hidden]")

    server.wait_for_commands(1)
    ((kind, fields),) = server.commands
    assert (kind, json.loads(fields["shown"]), fields["expected_revision"]) == ("clear", list(ROWS), "5")
    expect(_hidden_notice(page)).to_be_hidden()
    expect(_box(page, ROWS[0])).to_be_checked()
    assert _page_reads(server) == []
    assert server.checked == {ROWS[0]}


def test_a_submit_right_after_clear_writes_only_the_shown_rows(page):
    server = _DraftServer(page)
    server.checked = {ROWS[0], OFF_PAGE_MANAGEMENT_ROW}
    server.open()
    server.hold.add("clear")

    page.click("[data-clear-hidden]")
    page.click("#sync-selected")
    server.wait_for_commands(1)
    server.hold.clear()
    server.release("clear")
    server.wait_until(lambda: server.submits)

    assert server.written == {ROWS[0]}


def test_each_answer_of_the_draft_gives_the_number_of_hidden_selected_rows(page):
    server = _DraftServer(page)
    server.open()
    expect(_hidden_notice(page)).to_be_hidden()
    # Another tab of the user selected a row on another page, and this page read the draft since.
    server.checked = {OFF_PAGE_MANAGEMENT_ROW}

    _box(page, ROWS[0]).click()

    expect(_hidden_notice(page)).to_have_text("1 row Clear", use_inner_text=True)
    assert _page_reads(server) == []


def test_a_submit_states_the_rows_that_the_page_showed_at_the_click(page):
    server = _DraftServer(page)
    server.checked = {ROWS[1], OFF_PAGE_MANAGEMENT_ROW}
    server.open()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    page.click("#sync-selected")
    # This click comes after the submit, so it is input for the next one.
    _box(page, ROWS[2]).click()
    server.wait_for_commands(1)
    server.hold.clear()
    server.release("selection")
    server.wait_until(lambda: server.submits)

    (submit,) = server.submits
    assert json.loads(submit["shown"]) == list(ROWS)
    assert json.loads(submit["checked"]) == [ROWS[0], ROWS[1]]
    assert submit["hidden_rows"] == _digest({OFF_PAGE_MANAGEMENT_ROW})
    assert server.written == {ROWS[0], ROWS[1], OFF_PAGE_MANAGEMENT_ROW}


def test_a_submit_does_not_go_when_the_input_before_it_selects_a_hidden_row(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("management")

    # Set Primary IP selects a management row that the page does not show.
    page.check("#set-primary-ip-toggle-cb")
    page.click("#sync-selected")
    server.wait_for_commands(1)
    server.hold.clear()
    server.release("management")

    expect(_hidden_notice(page)).to_have_text("1 row Clear", use_inner_text=True)
    page.wait_for_function("!document.getElementById('sync-selected').disabled")
    page.wait_for_timeout(300)
    assert server.submits == []
    expect(page.locator("#librenms-draft-notice")).to_be_visible()

    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    assert server.submits[0]["hidden_rows"] == _digest({OFF_PAGE_MANAGEMENT_ROW})


def test_a_submit_does_not_go_when_the_input_before_it_replaces_the_hidden_row(page):
    server = _DraftServer(page)
    server.checked = {MANAGEMENT_ROW, "198.18.0.8/24"}
    server.open()
    expect(_hidden_notice(page)).to_have_text("1 row Clear", use_inner_text=True)
    server.hold.add("clear")

    # Clear takes one hidden row, and Set Primary IP selects another one: the number stays the same.
    page.click("[data-clear-hidden]")
    page.check("#set-primary-ip-toggle-cb")
    page.click("#sync-selected")
    server.wait_for_commands(1)
    server.hold.clear()
    server.release("clear")
    server.wait_for_commands(2)

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    page.wait_for_function("!document.getElementById('sync-selected').disabled")
    assert server.checked == {MANAGEMENT_ROW, OFF_PAGE_MANAGEMENT_ROW}
    assert server.submits == []


def test_a_submit_that_the_server_refuses_shows_the_reason_and_reads_the_tab(page):
    server = _DraftServer(page)
    server.open()
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    # The page does not know of the row that the draft holds.
    server.checked.add(OFF_PAGE_MANAGEMENT_ROW)
    server.wait_until(lambda: server.commands)

    page.click("#sync-selected")

    expect(page.locator("#htmx-modal-content")).to_contain_text(UNDISCLOSED)
    expect(_hidden_notice(page)).to_have_text("1 row Clear", use_inner_text=True)
    expect(_box(page, ROWS[0])).to_be_checked()
    assert server.written == set()


def test_a_page_read_keeps_the_messages_that_the_last_request_showed(page):
    server = _DraftServer(page)
    server.open()
    # The messages of the last request; NetBox's page, which a READ answers with, carries an empty container.
    page.evaluate(
        "document.getElementById('django-messages').innerHTML = '<div class=\"toast\" id=\"shown\">Synced</div>'"
    )

    page.click("#cables-tab")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator("#django-messages #shown")).to_have_count(1)
    expect(page.locator("#cables-tab")).to_have_count(1)


def test_a_refused_choice_is_dropped_and_the_input_after_it_still_goes(page):
    server = _DraftServer(page)
    server.open()
    server.deleted_vrfs = {"9"}
    row = f'tr[data-row-key="{ROWS[1]}"]'
    server.hold.add("choice")
    # Red is chosen after another window deleted it; a click and a valid choice wait behind it.
    page.select_option(f"{row} select", "9")
    server.wait_for_commands(1)
    _box(page, ROWS[0]).click()
    page.select_option(f"{row} select", "5")
    server.hold.clear()
    server.release("choice")

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    server.wait_until(lambda: _page_reads(server))
    # The refused choice is never sent again; the input after it is saved and the page shows the server state.
    assert [(kind, fields.get("value")) for kind, fields in server.commands] == [
        ("choice", "9"),
        ("selection", None),
        ("choice", "5"),
    ]
    expect(page.locator(f"{row} select")).to_have_value("5")
    expect(_box(page, ROWS[0])).to_be_checked()
    assert server.checked == {ROWS[0]}

    page.click("#cables-tab")
    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    page.click("#refresh")
    expect(page.locator("#librenms-ipaddress-table")).to_have_attribute("data-draft-id", "draft-1+")
    assert [kind for kind, _fields in server.commands].count("choice") == 2


def test_a_refused_choice_refuses_the_submit_queued_behind_it_until_the_tab_is_read_again(page):
    server = _DraftServer(page)
    server.open()
    server.deleted_vrfs = {"9"}
    row = f'tr[data-row-key="{ROWS[1]}"]'
    server.hold.add("choice")
    # Red is gone; the same row is checked and a bulk submit waits behind the refused choice.
    page.select_option(f"{row} select", "9")
    server.wait_for_commands(1)
    _box(page, ROWS[1]).click()
    page.click("#sync-selected")
    page.wait_for_timeout(200)
    server.hold.clear()
    server.release("choice")

    expect(page.locator("#librenms-draft-notice")).to_be_visible()
    server.wait_until(lambda: _page_reads(server))
    page.wait_for_timeout(300)
    # No submit wrote the row in the VRF that the page no longer showed.
    assert server.submits == []
    expect(page.locator(f"{row} select")).to_have_value("")
    expect(_box(page, ROWS[1])).to_be_checked()

    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    assert server.submits[0]["expected_revision"] == str(server.revision - 1)


def test_a_success_without_a_revision_keeps_the_write_and_offers_a_retry(page):
    """A session that ended answers a draft command with the login page: a success that names no revision."""
    server = _DraftServer(page)
    server.open()
    server.answers["selection"] = [200]

    _box(page, ROWS[0]).click()

    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    assert server.checked == set()
    page.click('[data-draft-notice="failed"] button')
    server.wait_for_commands(2)
    assert server.commands[1][1]["expected_revision"] == "5"
    assert _assignments(server.commands[1][1]) == {ROWS[0]: "on"}
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    assert server.checked == {ROWS[0]}


def test_a_row_read_that_reaches_no_server_reads_the_tab_again(page):
    server = _DraftServer(page)
    server.open()
    server.abort_rows = True

    page.select_option(f'tr[data-row-key="{ROWS[1]}"] select', "9")

    server.wait_until(lambda: f"{PAGE_URL}?tab=ipaddresses" in server.reads)
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] select')).to_have_value("9")
    expect(page.locator("#revision")).to_have_text("6")


def test_a_failed_back_navigation_offers_a_retry_that_shows_the_page_of_the_url(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    server.page_status = 500

    page.go_back()

    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    expect(page.locator("#cables-pane")).to_be_visible()
    server.page_status = 200
    page.click('[data-draft-notice="failed"] button')
    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"


def test_a_tab_click_that_a_failed_write_dropped_is_not_read_after_a_later_conflict(page):
    server = _DraftServer(page)
    server.open()
    server.answers["selection"] = [500]
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.click("#cables-tab")
    server.hold.clear()
    server.release("selection")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()

    # The retry conflicts, so the page reads the draft again: the page that it shows, not the dropped tab.
    server.change_elsewhere()
    page.click('[data-draft-notice="failed"] button')

    expect(page.locator('[data-draft-notice="conflict"]')).to_be_visible()
    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    page.wait_for_timeout(300)
    assert [url for url in server.reads if url.startswith(PAGE_URL)] == [f"{PAGE_URL}?tab=ipaddresses"]
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"


def test_a_page_without_the_sync_tabs_loads_whole(page):
    server = _DraftServer(page)
    server.open()
    server.blocked = True

    page.click("#cables-tab")

    expect(page.locator("#server-selection-blocked")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert server.errors == []


def test_a_tab_click_after_a_pending_write_shows_the_pane_of_its_tab(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)

    page.click("#cables-tab")
    server.hold.clear()
    server.release("selection")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator("#cables-pane")).to_be_visible()
    expect(page.locator("#librenms-sync-tabs")).to_have_attribute("data-active-tab", "cables")
    assert server.checked == {ROWS[0]}


def test_a_later_navigation_removes_the_retry_of_a_failed_one(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    server.page_status = 500
    page.go_back()
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()

    server.page_status = 200
    page.go_forward()

    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"


def test_a_tab_click_that_a_filter_replaced_is_not_read_after_the_write_retry(page):
    server = _DraftServer(page)
    server.open()
    server.answers["management"] = [500]
    server.hold.add("management")
    page.check("#set-primary-ip-toggle-cb")
    server.wait_for_commands(1)
    page.click("#cables-tab")
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    server.hold.clear()
    server.release("management")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()

    page.click('[data-draft-notice="failed"] button')

    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    page.wait_for_timeout(300)
    assert [url for url in server.reads if url.startswith(PAGE_URL)] == [f"{PAGE_URL}?tab=ipaddresses"]
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"


def test_a_back_that_a_failed_write_dropped_is_read_after_the_retry(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    page.click("#ipaddresses-tab")
    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    server.answers["selection"] = [500]
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)

    page.go_back()
    server.hold.clear()
    server.release("selection")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    page.click('[data-draft-notice="failed"] button')

    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert server.checked == {ROWS[0]}


def test_the_retry_of_a_failed_back_after_a_failed_filter_shows_the_page_of_the_url(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    _wait_for_htmx(page, "cables_filter-form")
    server.page_status = 500
    page.go_back()
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    server.filter_status = 500
    page.evaluate("document.getElementById('cables_filter-form').requestSubmit()")
    server.wait_until(lambda: any(url.startswith(FILTER_URL) for url in server.reads))
    page.wait_for_timeout(300)

    server.page_status = 200
    page.click('[data-draft-notice="failed"] button')

    # The retry reads the page of the browser URL, which Back set.
    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def test_a_back_that_two_failed_writes_dropped_is_read_after_the_last_retry(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    page.click("#ipaddresses-tab")
    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    server.answers["selection"] = [500, 500]
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.go_back()
    server.hold.clear()
    server.release("selection")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()

    page.click('[data-draft-notice="failed"] button')
    server.wait_for_commands(2)
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    page.click('[data-draft-notice="failed"] button')

    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert server.checked == {ROWS[0]}


def test_a_failed_filter_after_a_failed_back_offers_a_retry_that_shows_the_page_of_the_url(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    _wait_for_htmx(page, "cables_filter-form")
    server.page_status = 500
    page.go_back()
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    server.filter_status = 500
    server.hold.add("filter")
    page.evaluate("document.getElementById('cables_filter-form').requestSubmit()")
    server.wait_until(lambda: server.held)
    # The retry while the filter waits reads nothing: the filter is the READ of the page.
    page.click('[data-draft-notice="failed"] button')
    server.hold.clear()
    server.release("filter")

    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    server.page_status = 200
    page.click('[data-draft-notice="failed"] button')

    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def _cables_then_ip(page, server):
    """Visit Cables, then IP Addresses, so Back goes to Cables."""
    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    page.click("#ipaddresses-tab")
    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    _wait_for_htmx(page, "ipaddresses_filter-form")


def test_a_back_that_a_filter_replaced_is_read_after_the_write_retry(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    _cables_then_ip(page, server)
    server.answers["selection"] = [500]
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)

    page.go_back()
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    server.hold.clear()
    server.release("selection")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    page.click('[data-draft-notice="failed"] button')

    # The tabs show the page of the browser URL again.
    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert server.checked == {ROWS[0]}


def test_a_failed_write_after_a_failed_back_reads_the_page_of_the_url_at_its_retry(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    _cables_then_ip(page, server)
    server.page_status = 500
    page.go_back()
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    server.answers["selection"] = [500]
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    expect(page.locator('[data-draft-notice="failed"]')).to_contain_text("not saved")

    server.page_status = 200
    page.click('[data-draft-notice="failed"] button')

    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    assert server.checked == {ROWS[0]}


def test_a_failed_filter_without_a_page_url_after_input_reads_the_page_again(page):
    server = _DraftServer(page)
    server.open()
    server.filter_status = 500
    server.hold.add("filter")
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")
    server.wait_until(lambda: server.held)
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)

    server.hold.clear()
    server.release("filter")

    server.wait_until(lambda: f"{PAGE_URL}?tab=ipaddresses" in server.reads)
    expect(page.locator("#revision")).to_have_text("6")
    expect(_box(page, ROWS[0])).to_be_checked()
    assert server.errors == []


def test_a_refresh_after_a_failed_write_that_dropped_back_reads_the_page_of_the_url(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    _cables_then_ip(page, server)
    server.answers["selection"] = [500]
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.go_back()
    server.hold.clear()
    server.release("selection")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()

    # Refresh tries the failed write again first, as the retry button does.
    page.click("#refresh")

    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def test_a_filter_answer_without_its_page_url_loads_the_page_whole(page):
    server = _DraftServer(page)
    server.open()
    server.filter_page_url = False
    page.evaluate("window.unloadMarker = true")

    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")

    page.wait_for_function("window.unloadMarker === undefined")
    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    assert server.errors == []


def test_a_submit_answer_with_a_malformed_revision_reads_the_tab_before_any_more_input(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    server.submit_revision = "6, 6"
    page.click("#sync-selected")
    server.wait_until(lambda: server.submits)
    _box(page, ROWS[1]).click()
    server.hold.clear()
    server.release("submit")

    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    page.wait_for_timeout(300)
    assert server.commands == []
    _box(page, ROWS[2]).click()
    server.wait_for_commands(1)
    assert server.commands[0][1]["expected_revision"] == str(server.revision - 1)


def test_the_retry_of_a_failed_tab_click_goes_to_its_tab(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    server.page_status = 500

    page.click("#cables-tab")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=ipaddresses"
    server.page_status = 200
    page.click('[data-draft-notice="failed"] button')

    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    expect(page.locator("#cables-pane")).to_be_visible()


def test_a_read_that_a_failed_write_dropped_goes_after_the_retry(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("management")
    page.check("#set-primary-ip-toggle-cb")
    server.wait_for_commands(1)
    server.answers["selection"] = [500]
    _box(page, ROWS[0]).click()
    page.wait_for_timeout(200)

    # The command asks for the tab's results; the batch behind it fails and drops that READ.
    server.hold.clear()
    server.release("management")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    assert server.reads == []
    page.click('[data-draft-notice="failed"] button')

    server.wait_until(lambda: server.reads == [f"{PAGE_URL}?tab=ipaddresses"])
    expect(_box(page, MANAGEMENT_ROW)).to_be_checked()
    expect(_box(page, ROWS[0])).to_be_checked()


# =============================================================================
# The recovery invariant over short failure sequences
# =============================================================================

# One user operation per name: the request kind whose answer it takes, and the script that starts it.
_OPERATIONS = {
    # Set Primary IP: its command selects the management row, and the READ of the tab after it shows the row.
    # On a pane without the toggle, a command's lnms-results-stale event starts the READ.
    "read": (
        "page",
        "const toggle = document.getElementById('set-primary-ip-toggle-cb');"
        "toggle ? toggle.click() : document.dispatchEvent(new CustomEvent('lnms-results-stale'));",
    ),
    "write": (
        "selection",
        "[...document.querySelectorAll('tr[data-row-key] input[name=select]')].find((box) => !box.checked)?.click();",
    ),
    # IP page 2 from the IP pane, IP Addresses from the Cables pane: never the page that Back shows.
    "link": ("page", "document.querySelector('#librenms-sync-tabs [data-op-link]').click();"),
    "back": ("page", "history.back();"),
    "filter": ("filter", "document.querySelector('#librenms-sync-tabs .sync-filter-form').requestSubmit();"),
}
_ANY = [(name, ok) for ok in (False, True) for name in _OPERATIONS]
# Every ordered pair of operations in which at least one fails, the second started after the first ended; and
# every operation with a failing write started at once behind it, so a READ can wait behind the write.
# A write after a Back that succeeded has no checkbox (Cables), and two writes at once are one batch.
_SEQUENCES = [
    *(
        ("after", first, second)
        for first in _ANY
        for second in _ANY
        if not (first[1] and second[1]) and not (first == ("back", True) and second[0] == "write")
    ),
    *(("at-once", first, ("write", False)) for first in _ANY if first[0] != "write"),
]


def _sequence_id(sequence):
    mode, *operations = sequence
    return mode + "-" + "-".join(f"{name}-{'ok' if ok else 'fail'}" for name, ok in operations)


def _invariant_problems(page, server):
    """Return how the page breaks the invariant: the tabs show the URL's page and the draft, and no notice asks."""
    url_query = parse_qs(urlsplit(page.url).query)
    shown_query = parse_qs(page.locator("#shown-query").first.text_content())
    problems = []
    if shown_query != url_query:
        problems.append(f"the tabs show {shown_query}, the URL names {url_query}")
    if page.locator("#librenms-draft-notice").count():
        problems.append("a notice remains")
    shown = page.evaluate(
        """() => Object.fromEntries([...document.querySelectorAll('tr[data-row-key]')].map(
            (row) => [row.dataset.rowKey, row.querySelector('input[name="select"]').checked]))"""
    )
    wrong = sorted(key for key, checked in shown.items() if checked != (key in server.checked))
    if wrong:
        problems.append(f"the checkboxes of {wrong} are not the draft")
    return problems


@pytest.mark.parametrize("sequence", _SEQUENCES, ids=_sequence_id)
def test_after_a_short_failure_sequence_and_its_retries_the_page_shows_the_url_and_the_draft(page, sequence):
    """
    Start two operations, one after the other or at once; then answer every request and retry while a notice asks.

    The page must then show the page of its browser URL, the checkboxes of the draft, and no notice. Limits:
    two operations from one starting page (IP Addresses, with Cables behind Back), one answer per operation
    (the Set Primary IP command always succeeds; the READ after it takes the answer), 500 as the only
    failure, and no other window.
    """
    server = _DraftServer(page)
    server.panes = True
    server.open()
    _cables_then_ip(page, server)
    mode, *operations = sequence
    for name, ok in operations:
        kind = _OPERATIONS[name][0]
        server.answers.setdefault(kind, []).append((204 if kind == "selection" else 200) if ok else 500)
    if mode == "at-once":
        page.evaluate("\n".join("{" + _OPERATIONS[name][1] + "}" for name, _ok in operations))
    else:
        for name, _ok in operations:
            page.evaluate(_OPERATIONS[name][1])
            page.wait_for_timeout(300)

    problems = None
    for _attempt in range(40):
        page.wait_for_timeout(100)
        retry = page.locator("#librenms-draft-notice button")
        if retry.count():
            retry.first.click()
            continue
        problems = _invariant_problems(page, server)
        # Every answer of the sequence went out, so each failure happened.
        problems += [f"the {kind} answers {left} were not used" for kind, left in server.answers.items() if left]
        if not problems:
            break
    assert problems == [], problems
    assert server.errors == []


def test_the_retry_after_a_failed_link_and_then_a_failed_back_restores_the_page_of_back(page):
    server = _DraftServer(page)
    server.panes = True
    server.open()
    _cables_then_ip(page, server)
    server.page_status = 500
    page.click("#page-2")
    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    page.go_back()
    page.wait_for_url(f"{PAGE_URL}?tab=cables")
    page.wait_for_timeout(300)

    server.page_status = 200
    page.click('[data-draft-notice="failed"] button')

    # The latest failure decides: Back went to Cables, so Try again shows Cables and keeps Forward.
    expect(page.locator("#cables-pane")).to_be_visible()
    assert page.url == f"{PAGE_URL}?tab=cables"
    page.go_forward()
    page.wait_for_url(f"{PAGE_URL}?tab=ipaddresses")


def test_a_reread_that_waits_for_a_cancelled_filter_is_owed(page):
    server = _DraftServer(page)
    server.open()
    _wait_for_htmx(page, "ipaddresses_filter-form")
    # Another script cancels the filter when htmx sends it, as the sync page does for a stale delayed search.
    page.evaluate(
        """document.addEventListener('htmx:configRequest', (event) => {
            if (event.detail.elt.id === 'ipaddresses_filter-form') event.preventDefault();
        })"""
    )
    server.hold.add("management")
    page.check("#set-primary-ip-toggle-cb")
    server.wait_for_commands(1)
    page.evaluate("document.getElementById('ipaddresses_filter-form').requestSubmit()")

    # The command asks for a reread, which waits for the filter; then the filter is cancelled.
    server.hold.clear()
    server.release("management")

    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    page.click('[data-draft-notice="failed"] button')
    expect(_box(page, MANAGEMENT_ROW)).to_be_checked()
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def test_a_row_read_that_answers_no_row_reads_the_tab(page):
    server = _DraftServer(page)
    server.open()
    server.row_answers.append("<!doctype html><html><body><form id='login'>Log in</form></body></html>")

    page.select_option(f'tr[data-row-key="{ROWS[1]}"] select', "9")

    server.wait_until(lambda: f"{PAGE_URL}?tab=ipaddresses" in server.reads)
    expect(page.locator(f'tr[data-row-key="{ROWS[1]}"] select')).to_have_value("9")
    expect(page.locator("#login")).to_have_count(0)


@pytest.mark.parametrize("header", ["9" * 400, "9007199254740993"], ids=["infinity", "unsafe-integer"])
def test_a_command_answer_with_a_revision_beyond_the_safe_integers_is_no_acknowledgement(page, header):
    server = _DraftServer(page)
    server.open()
    server.revision_headers.append(header)

    _box(page, ROWS[0]).click()

    expect(page.locator('[data-draft-notice="failed"]')).to_be_visible()
    page.click('[data-draft-notice="failed"] button')
    server.wait_for_commands(2)
    # The retry names the last revision that the page knows, not an unbounded one.
    assert server.commands[1][1]["expected_revision"] == "5"
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)
    assert server.checked == {ROWS[0]}


def test_a_queued_submit_posts_the_options_that_the_user_saw_at_the_click(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    page.click("#sync-selected")

    # The submit waits for the write in flight; the user turns the option on for a later submit.
    page.check("#create-missing-interfaces-toggle-cb")
    server.hold.clear()
    server.release("selection")
    server.wait_until(lambda: server.submits)

    assert "create-missing-interfaces-toggle" not in server.submits[0]
    assert server.submits[0]["expected_revision"] == "6"


def test_the_unload_sends_no_rows_while_a_write_is_unanswered(page):
    server = _DraftServer(page)
    server.open()
    # Another window changed the draft, so the write in flight is refused; its answer has not come.
    server.change_elsewhere()
    server.hold.add("selection")
    _box(page, ROWS[0]).click()
    server.wait_for_commands(1)
    _box(page, ROWS[1]).click()

    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
    page.wait_for_timeout(300)

    # The beacon would have named the revision of the other window.
    assert len(server.commands) == 1
    assert server.checked == set()


def test_back_to_the_first_page_without_a_tab_shows_its_tab(page):
    server = _DraftServer(page)
    server.panes = True
    server.server_key = "default"
    page.goto(PAGE_URL)
    page.wait_for_function("history.state && history.state.lnmsSync === true")
    assert page.url == f"{PAGE_URL}?tab=ipaddresses&server_key=default"

    page.click("#cables-tab")
    expect(page.locator("#cables-pane")).to_be_visible()
    # The server now remembers the cables tab for a URL that names none.
    page.go_back()

    expect(page.locator("#librenms-ipaddress-table")).to_be_visible()
    expect(page.locator("#cables-pane")).to_have_count(0)


def test_a_read_that_answers_with_another_server_loads_the_page_whole(page):
    server = _DraftServer(page)
    server.server_key = "first"
    server.open()
    page.evaluate("window.__sameDocument = true")

    # Another window made another server the preferred one, and the READ follows the redirect to it.
    server.server_key = "second"
    page.evaluate("document.dispatchEvent(new CustomEvent('lnms-results-stale'))")

    page.wait_for_function("window.__sameDocument === undefined")
    expect(page.locator("#librenms-sync-tabs")).to_have_attribute("data-server-key", "second")


@pytest.mark.parametrize("answer", ["network-error", "server-error"])
def test_a_failed_command_whose_form_left_the_page_does_not_hold_back_the_queue(page, answer):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    _row_action(page, ROWS[1])
    server.wait_until(lambda: server.held)

    # The cache expired: another script replaces the tab content, and the form of the command goes with it.
    page.evaluate("document.getElementById('ipaddress-sync-form').remove()")
    _kind, route, _answer = server.held.pop()
    route.abort() if answer == "network-error" else route.fulfill(status=500, body="")
    page.click("#cables-tab")

    page.wait_for_url(f"{PAGE_URL}?tab=cables")


def test_a_row_read_does_not_cancel_a_search_that_waits_for_its_delay(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("choice")
    page.locator(f'tr[data-row-key="{ROWS[1]}"] select.vrf-select').select_option("5")
    server.wait_for_commands(1)

    page.fill("#filter-q", "198.18.0.2")
    server.hold.clear()
    server.release("choice")
    # The row is read again before the search delay ends.
    server.wait_until(lambda: any(url.startswith(ROW_URL) for url in server.reads))

    server.wait_until(lambda: any(url.startswith(FILTER_URL) for url in server.reads))
    expect(page.locator("#shown-query")).to_have_text("ipaddresses_q=198.18.0.2")


def test_a_row_read_does_not_stop_a_running_filter(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("filter")
    page.fill("#filter-q", "198.18.0.2")
    server.wait_until(lambda: len(server.held) == 1)
    page.locator(f'tr[data-row-key="{ROWS[1]}"]').evaluate(
        "row => row.dispatchEvent(new CustomEvent('librenms:row-read'))"
    )
    server.wait_until(lambda: any(url.startswith(ROW_URL) for url in server.reads))
    page.wait_for_timeout(200)

    server.release("filter")
    expect(page.locator("#shown-query")).to_have_text("ipaddresses_q=198.18.0.2")


@pytest.mark.parametrize("order", ["filter runs", "filter waits"])
def test_a_background_save_of_a_row_does_not_cancel_a_filter(page, order):
    server = _DraftServer(page)
    server.open()
    server.hold.update({"filter", "selection"})
    if order == "filter runs":
        page.fill("#filter-q", "198.18.0.2")
        server.wait_until(lambda: len(server.held) == 1)
        _box(page, ROWS[1]).click()
        server.wait_for_commands(1)
        server.release("filter")
    else:
        _box(page, ROWS[1]).click()
        server.wait_for_commands(1)
        page.fill("#filter-q", "198.18.0.2")
        page.wait_for_timeout(700)
    server.hold.clear()
    server.release("selection")

    expect(page.locator("#shown-query")).to_have_text("ipaddresses_q=198.18.0.2")
    expect(_box(page, ROWS[1])).to_be_checked()
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


@pytest.mark.parametrize("pending", ["queued", "delayed"])
def test_a_filter_that_waits_when_a_sync_starts_is_not_sent_and_the_results_are_read(page, pending):
    server = _DraftServer(page)
    server.open()
    server.hold.update({"selection", "submit"})
    _box(page, ROWS[0]).click()
    page.click("#sync-selected")
    server.wait_for_commands(1)
    page.fill("#filter-q", "198.18.0.2")
    if pending == "queued":
        # The search joins the queue behind the sync, which waits for the save of the row.
        page.wait_for_timeout(700)
    server.hold.discard("selection")
    server.release("selection")
    server.wait_until(lambda: len(server.submits) == 1)
    server.release("submit")

    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text(str(server.revision))
    page.wait_for_timeout(700)
    assert not any(url.startswith(FILTER_URL) for url in server.reads)
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


def test_a_search_typed_during_a_sync_does_not_hold_back_the_read_of_the_results(page):
    server = _DraftServer(page)
    server.open()
    server.hold.add("submit")
    _box(page, ROWS[0]).click()
    page.click("#sync-selected")
    server.wait_until(lambda: len(server.submits) == 1)
    page.fill("#filter-q", "198.18.0.2")
    server.release("submit")

    server.wait_until(lambda: any(url.startswith(PAGE_URL) for url in server.reads))
    expect(page.locator("#revision")).to_have_text(str(server.revision))
    page.wait_for_timeout(700)
    assert not any(url.startswith(FILTER_URL) for url in server.reads)
    expect(page.locator("#librenms-draft-notice")).to_have_count(0)


@pytest.mark.parametrize("start", ["typed", "submitted"])
def test_a_filter_during_a_refresh_keeps_the_answer_of_the_refresh(page, start):
    server = _DraftServer(page)
    server.open()
    server.hold.add("refresh")
    page.click("#refresh")
    server.wait_until(lambda: len(server.held) == 1)
    page.fill("#filter-q", "198.18.0.2")
    if start == "submitted":
        page.press("#filter-q", "Enter")
    server.release("refresh")

    expect(page.locator("#revision")).to_have_text("0")
    page.wait_for_timeout(700)
    assert server.reads == []
    # The answer brings its own search field, which shows the applied search.
    expect(page.locator("#filter-q")).to_have_value("198.18")


def test_a_move_reads_the_merge_banner_again_with_the_tab(page):
    server = _DraftServer(page)
    server.open()
    page.evaluate("window.__sameDocument = true")
    expect(page.locator("#librenms-merge-banner")).to_have_text("Transfer primary IPv4")

    page.click("#move")
    page.click("#librenms-confirm-modal [data-confirm-accept]")

    expect(page.locator("#librenms-merge-banner")).to_have_text("No address")
    # The other out-of-band parts of the page stay out, so the message of the move still shows.
    expect(page.locator("#django-messages .toast")).to_have_count(1)
    assert page.evaluate("window.__sameDocument") is True


def test_input_after_a_confirmation_takes_the_revision_that_it_left(page):
    server = _DraftServer(page)
    server.conflicts.add(ROWS[1])
    server.open()
    _row_action(page, ROWS[1])
    expect(page.locator("#htmx-modal.show")).to_be_visible()
    server.hold.add("page")
    page.click("#confirm-change")
    server.wait_until(lambda: len(server.submits) == 2)
    assert (server.submits[1]["force_selected"], server.submits[1]["draft_id"]) == ("1", "draft-1")
    expect(page.locator("#htmx-modal")).to_be_hidden()

    # The READ of the changed tab has not answered yet.
    _box(page, ROWS[2]).click()
    server.wait_for_commands(1)

    assert server.commands[0][1]["expected_revision"] == "6"
    assert server.checked == {ROWS[2]}
