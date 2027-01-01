"""
Drive the VLAN tab and the VLAN writer through their real routes with confirmation tokens.

The tokens come from the rendered tab (with a scope that the user's draft chose) or the rename disclosure,
so a test approves exactly what the assessment offered.
"""

import re
from html import unescape
from urllib.parse import urlencode

from django.urls import reverse

from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.confirmation_intent import FIELD
from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_source_snapshot
from netbox_librenms_plugin.tests.view_test_helpers import draft_tab, select_rows

_ROW = re.compile(r'<tr\b[^>]*\bdata-vlan-id="(\d+)"[^>]*>', re.S)
_TOKEN = re.compile(r'\bdata-evidence="([^"]*)"')


def seed_vlans(device, rows, server_key="default"):
    """Store a VLAN source snapshot holding *rows*."""
    seed_source_snapshot(device, Resource.VLANS, server_key, vlans=rows)


def row_tokens(html):
    """Return the token that each rendered VLAN row offers, by VID; a row without an offer maps to ''."""
    tokens = {}
    for row in _ROW.finditer(html):
        token = _TOKEN.search(row.group(0))
        tokens[int(row.group(1))] = unescape(token.group(1)) if token else ""
    return tokens


def tab_tokens(client, device, server_key="default", **params):
    """Render the VLAN tab fragment as the logged-in user and return its row tokens by VID."""
    url = reverse(
        "plugins:netbox_librenms_plugin:sync_cache_fragment",
        kwargs={"object_type": "device", "pk": device.pk, "tab": "vlans"},
    )
    query = {"server_key": server_key, "vlans_per_page": "100", **params}
    response = client.get(f"{url}?{urlencode(query)}")
    assert response.status_code == 200, response.content
    return row_tokens(response.content.decode())


def sync_url(device):
    """Return the VLAN synchronization route of *device*."""
    return reverse(
        "plugins:netbox_librenms_plugin:sync_selected_vlans",
        kwargs={"object_type": "device", "object_id": device.pk},
    )


def sync(client, device, tokens, *, confirm=False, server_key="default", htmx=True, **fields):
    """POST *tokens* to the VLAN writer and return the response."""
    data = {"server_key": server_key, "action": "create_vlans", FIELD: list(tokens), **fields}
    if confirm:
        data["confirm_conflicts"] = "1"
    return client.post(sync_url(device), data, **({"HTTP_HX_REQUEST": "true"} if htmx else {}))


def chosen_token(client, device, vid, group, *, server_key="default"):
    """
    Choose *group* (None is Global) for the row *vid* in the user's VLAN draft, as the page does.

    Returns:
        str: The token that the row offers with the choice, or "" when it offers none.

    """
    from netbox_librenms_plugin.assessment.vlans import scope_choice

    value = scope_choice(group.pk if group is not None else None)
    select_rows(client, device, "vlans", [], server_key=server_key, choices={str(vid): value})
    return draft_tab(client, device, "vlans", server_key=server_key).rows[str(vid)].get("data-evidence", "")


def message_texts(response):
    """Return the texts of the messages that a test client response queued."""
    return [str(message) for message in response.wsgi_request._messages]


def assessed_tokens(device, user, server_key="default", *, choices=None):
    """Assess the device's VLAN snapshot as *user*, the way the tab does, and return the row tokens by VID."""
    from netbox_librenms_plugin import confirmation_intent, source_cache
    from netbox_librenms_plugin.assessment.vlans import assess, scope_choice
    from netbox_librenms_plugin.views.object_sync.devices import DeviceVLANTableView

    view = DeviceVLANTableView()
    groups = view.get_vlan_groups_for_device(device, user=user)
    rows = assess(
        source_cache.read(device, Resource.VLANS, server_key),
        subject=device,
        groups=groups,
        vlans=view._build_vlan_lookup_maps(groups, user=user)["vid_to_vlans"],
        context=confirmation_intent.context_for(user, device, server_key),
        choices={vid: scope_choice(group) for vid, group in (choices or {}).items()},
    ).rows
    return {row["vlan_id"]: row["confirmation_intent"] for row in rows if row["vlan_id"] is not None}
