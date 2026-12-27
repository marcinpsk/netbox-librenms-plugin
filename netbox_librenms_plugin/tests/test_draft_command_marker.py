"""
Guards for the templates of the tabs on the draft (Interfaces, IP Addresses, VLANs), which ``sync_draft.js`` drives.

Every element that posts carries ``data-draft-command``. The draft writer keys on that marker alone: a post that
it does not see as a command neither waits for the draft writes nor makes the READs sent before it stale, so an
older READ can show the tab from before the change.

No template of a tab holds a modal element. A READ replaces the tab content, and an open dialog in it would go
with it and leave its backdrop: a dialog renders into ``#htmx-modal``, outside the tabs.

Every control that loads the shared dialog has ``hx-sync="#htmx-modal-content:replace"``: the last dialog that the
user asked for ends the request of the one before it, so a late answer never replaces the newer dialog. This scan
reads every template and table module of the plugin. Limit: it does not read attributes in a Python dict.

The other scans read the templates that the views of each tab name, every plugin template that they include, and the
markup that the tables of the tabs render in Python. Limit: an include whose name is a variable is not followed.
"""

import ast
import re
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
TEMPLATES = PACKAGE / "templates"
TAB_VIEWS = {
    "interfaces": (
        "views/base/interfaces_view.py",
        "views/object_sync/interface_draft.py",
        "views/sync/interfaces.py",
        "views/object_sync/cache_status.py",
        "views/object_sync/devices.py",
    ),
    "ipaddresses": ("views/base/ip_addresses_view.py", "views/sync/ip_addresses.py"),
    "vlans": ("views/base/vlan_table_view.py", "views/sync/vlans.py"),
}
PLUGIN_TEMPLATE = re.compile(r"""["'](netbox_librenms_plugin/[\w/.-]+\.html)["']""")
INCLUDE = re.compile(r"""\{%\s*include\s+["'](netbox_librenms_plugin/[\w/.-]+\.html)["']""")
# One opening tag; a template tag inside it can hold ">".
OPENING_TAG = re.compile(r"<[a-zA-Z][\w-]*((?:[^>{]|\{[^}]*\})*)>")
POSTS = re.compile(r"""\bmethod\s*=\s*["']post["']|\bhx-(?:post|put|patch|delete)\s*=""", re.IGNORECASE)
MARKER = re.compile(r"""\bdata-draft-command\s*=\s*["'](?:draft|confirm|choice|action|refresh)["']""")
MODAL = re.compile(r"""\bclass\s*=\s*(?:"[^"]*(?<![\w-])modal(?![\w-])|'[^']*(?<![\w-])modal(?![\w-]))""")
LOADS_DIALOG = re.compile(r"""(?=.*\bhx-get\s*=)(?=.*\bhx-target\s*=\s*["']\#htmx-modal-content["'])""", re.DOTALL)
REPLACES_DIALOG = re.compile(r"""\bhx-sync\s*=\s*["']\#htmx-modal-content:replace["']""")


# The tables of the tabs on the draft, which render some posting elements in Python.
TAB_TABLES = ("tables/interfaces.py", "tables/vlans.py", "tables/ipaddresses.py", "tables/draft_rows.py")


def python_markup(path):
    """Return each string of the module *path*: a constant, or an f-string with each placeholder as ``{}``."""
    return source_markup((PACKAGE / path).read_text(encoding="utf-8"))


def source_markup(source):
    """Return each string literal of the Python *source*; an f-string is one string, its placeholders ``{}``."""
    tree = ast.parse(source)
    in_fstring = {id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values}
    texts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            texts.append("".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in in_fstring:
            texts.append(node.value)
    return texts


def tab_templates(tab):
    """Return the plugin templates that the views of *tab* render, with every plugin template that they include."""
    pending = {
        name
        for view in TAB_VIEWS[tab]
        for name in PLUGIN_TEMPLATE.findall((PACKAGE / view).read_text(encoding="utf-8"))
    }
    found = set()
    while pending:
        name = pending.pop()
        if name not in found:
            found.add(name)
            pending.update(INCLUDE.findall((TEMPLATES / name).read_text(encoding="utf-8")))
    return found


def modal_tags(text):
    """Return each opening tag in *text* whose class names a modal."""
    return [tag.group(0) for tag in OPENING_TAG.finditer(text) if MODAL.search(tag.group(1))]


def unmarked_posting_tags(text):
    """Return each opening tag in *text* that posts and carries no draft command marker."""
    return [
        tag.group(0)
        for tag in OPENING_TAG.finditer(text)
        if POSTS.search(tag.group(1)) and not MARKER.search(tag.group(1))
    ]


@pytest.mark.parametrize(
    ("tab", "templates"),
    [
        (
            "interfaces",
            {
                "_interface_sync_content.html",
                "inc/_interface_sync_refresh.html",
                "htmx/interface_members.html",
                "htmx/interface_type_help.html",
                "htmx/interface_vlans.html",
                "htmx/netbox_only_interfaces.html",
                "htmx/relationship_diagnostics.html",
            },
        ),
        (
            "ipaddresses",
            {
                "_ipaddress_sync_content.html",
                "inc/_ipaddress_sync_refresh.html",
                "htmx/ip_address_conflicts.html",
                "ip_address_conflicts_page.html",
            },
        ),
        (
            "vlans",
            {
                "_vlan_sync_content.html",
                "inc/_vlan_sync_refresh.html",
                "htmx/vlan_conflicts.html",
                "vlan_conflicts_page.html",
            },
        ),
    ],
)
def test_the_scan_reads_the_tab_and_its_dialogs(tab, templates):
    assert {f"netbox_librenms_plugin/{name}" for name in templates} <= tab_templates(tab)


@pytest.mark.parametrize("tab", sorted(TAB_VIEWS))
def test_every_element_that_posts_in_the_tab_and_its_dialogs_is_a_draft_command(tab):
    unmarked = {
        name: tags
        for name in sorted(tab_templates(tab))
        if (tags := unmarked_posting_tags((TEMPLATES / name).read_text(encoding="utf-8")))
    }

    assert not unmarked, f"give each of these a data-draft-command marker (see sync_draft.js): {unmarked}"


@pytest.mark.parametrize(
    ("markup", "unmarked"),
    [
        ('<form method="post" action="/sync/">', True),
        ('<form method="POST">', True),
        ('<button type="button" {% if key %}hx-post="{% url \'x\' %}"{% endif %}>', True),
        ('<div hx-delete="/row/">', True),
        ('<form method="post" data-draft-command="action">', False),
        ('<button {% if a > b %}hx-post="/x/"{% endif %} data-draft-command="draft">', False),
        ('<form method="get" hx-get="/filter/">', False),
        ('<form method="post" data-draft-command="other">', True),
    ],
)
def test_the_check_finds_an_element_that_posts_without_a_marker(markup, unmarked):
    assert bool(unmarked_posting_tags(markup)) is unmarked


@pytest.mark.parametrize("path", TAB_TABLES)
def test_every_element_that_posts_in_the_tables_of_the_tabs_is_a_draft_command(path):
    unmarked = [tag for text in python_markup(path) for tag in unmarked_posting_tags(text)]

    assert not unmarked, f"give each of these a data-draft-command marker (see sync_draft.js): {unmarked}"


@pytest.mark.parametrize(
    ("source", "unmarked"),
    [
        ("f'<button hx-post=\"{url}\">Sync</button>'", True),
        ('f\'<button data-draft-command="action" hx-post="{url}">Sync</button>\'', False),
        ("'<form method=\"post\">'", True),
    ],
)
def test_the_table_scan_reads_an_f_string_as_one_markup(source, unmarked):
    assert bool([tag for text in source_markup(source) for tag in unmarked_posting_tags(text)]) is unmarked


@pytest.mark.parametrize("tab", sorted(TAB_VIEWS))
def test_no_template_of_the_tab_holds_a_modal(tab):
    modals = {
        name: tags for name in sorted(tab_templates(tab)) if (tags := modal_tags((TEMPLATES / name).read_text("utf-8")))
    }

    assert not modals, f"render each of these on demand into #htmx-modal: {modals}"


@pytest.mark.parametrize(
    ("markup", "modal"),
    [
        ('<div class="modal fade" id="helpModal">', True),
        ("<div id='helpModal' class='fade modal'>", True),
        ('<div class="modal{% if wide %} modal-lg{% endif %}">', True),
        ('<div class="{% if full_page %}card-header{% else %}modal-header{% endif %}">', False),
        ('<button data-bs-dismiss="modal" class="btn">', False),
    ],
)
def test_the_check_finds_a_modal(markup, modal):
    assert bool(modal_tags(markup)) is modal


def unsynced_dialog_openers(texts):
    """Return each of *texts*, the attributes of one element, that loads the shared dialog beside another request."""
    return [text for text in texts if LOADS_DIALOG.match(text) and not REPLACES_DIALOG.search(text)]


def test_the_last_opened_dialog_ends_the_request_of_the_one_before():
    sources = {
        path: [tag.group(1) for tag in OPENING_TAG.finditer(path.read_text(encoding="utf-8"))]
        for path in TEMPLATES.rglob("*.html")
    } | {path: python_markup(path.relative_to(PACKAGE)) for path in (PACKAGE / "tables").glob("*.py")}
    unsynced = {
        str(path.relative_to(PACKAGE)): found
        for path, texts in sources.items()
        if (found := unsynced_dialog_openers(texts))
    }

    assert not unsynced, f'give each of these hx-sync="#htmx-modal-content:replace": {unsynced}'


@pytest.mark.parametrize(
    ("attributes", "unsynced"),
    [
        ('hx-get="/help/" hx-target="#htmx-modal-content"', True),
        ('hx-get="/help/" hx-target="#htmx-modal-content" hx-sync="this"', True),
        ('hx-target="#htmx-modal-content" hx-sync="#htmx-modal-content:replace" hx-get="/help/"', False),
        ('hx-post="/sync/" hx-target="#htmx-modal-content"', False),
        ('hx-get="/rows/" hx-target="#cable-sync-content"', False),
    ],
)
def test_the_check_finds_a_dialog_opener_beside_another_request(attributes, unsynced):
    assert bool(unsynced_dialog_openers([attributes])) is unsynced
