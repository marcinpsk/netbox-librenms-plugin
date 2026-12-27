"""Seed the interface snapshot and post the interface sync as the browser does, for end-to-end sync tests."""

import json
import re
from types import SimpleNamespace

from core.models import ObjectChange
from dcim.models import Interface
from django.contrib.auth import get_user
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.interfaces import InterfaceChoices, plan_interface_rows
from netbox_librenms_plugin.interface_rules import InterfaceRuleMatcher
from netbox_librenms_plugin.interface_state import load_interface_state
from netbox_librenms_plugin.middleware import REQUEST_FAILED_EVENT
from netbox_librenms_plugin.selection_draft import Assignment, Intent
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.sync_view_scope import SyncViewScope
from netbox_librenms_plugin.tests.conftest import make_interface, make_superuser
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import interface_rows, seed_interfaces_snapshot
from netbox_librenms_plugin.tests.view_test_helpers import (
    draft_state,
    draft_tab,
    make_request,
    messages_on,
    row_action_fields,
)
from netbox_librenms_plugin.views.base.interfaces_view import INTERFACE_DRAFT
from netbox_librenms_plugin.views.mixins import VlanAssignmentMixin
from netbox_librenms_plugin.views.sync.interfaces import SyncInterfacesView

SERVER_KEY = "default"
SYNCED = "Selected interfaces synced successfully."


def sync_port(port_id, name, *, alias="", mac="", if_type="ethernetCsmacd", **extra):
    """Return one cached LibreNMS port row; *extra* adds keys such as the VLAN fields."""
    return {
        "port_id": port_id,
        "ifName": name,
        "ifDescr": name,
        "ifType": if_type,
        "ifAdminStatus": "up",
        "ifSpeed": 1_000_000_000,
        "ifMtu": 1500,
        "ifPhysAddress": mac,
        "ifAlias": alias,
        **extra,
    }


def seed_ports(owner, ports, port_stack=(), **kwargs):
    """Store an interfaces snapshot of *owner* with *ports* and the *port_stack* pairs, as a refresh of the tab does."""
    return seed_interfaces_snapshot(owner, ports, port_stack, server_key=SERVER_KEY, **kwargs)


def plan_device_rows(subject, ports, *, user=None, port_stack=(), oob_ports=None, **choices):
    """
    Plan *ports* as the tab does: the assessed snapshot against the state that *user* may see.

    Returns:
        tuple: The ``InterfaceState`` and the plans by port ID. *choices* are the fields of ``InterfaceChoices``.

    """
    user = user or make_superuser("row-plan-user")
    seed_ports(subject, ports, port_stack, oob_ports=oob_ports)
    assessment = interface_rows(subject)
    chassis = SyncViewScope(user, subject).chassis
    state = load_interface_state(
        subject,
        members=chassis.attribution_members,
        visible_ids=chassis.visible_ids,
        user=user,
        server_key=SERVER_KEY,
        ports=assessment["ports"],
        rules=InterfaceRuleMatcher.load(),
        vlan_scopes=VlanAssignmentMixin().interface_vlan_scopes(chassis.visible, user),
        compared=True,
    )
    return state, plan_interface_rows(assessment, InterfaceChoices(**choices), state, name_field="ifName")


def bound_interface(device, name, port_id, *, iface_type="other"):
    """Create an interface on *device* that is bound to LibreNMS port *port_id*."""
    interface = make_interface(device, name, iface_type=iface_type)
    seed_mapping(interface, SERVER_KEY, own=port_id, save=False)
    interface.save()
    return interface


def synced_interface(device, name, port_id, **fields):
    """Return an interface that a sync of ``sync_port(port_id, name)`` leaves unchanged, with *fields* set."""
    from dcim.models import Interface

    interface = bound_interface(device, name, port_id)
    Interface.objects.filter(pk=interface.pk).update(speed=1_000_000, mtu=1500, enabled=True, **fields)
    interface.refresh_from_db()
    return interface


def _object_type(owner):
    """Return the URL object type of *owner*, a Device or a VirtualMachine."""
    from virtualization.models import VirtualMachine

    return "virtualmachine" if isinstance(owner, VirtualMachine) else "device"


def sync_page(owner):
    """Return the absolute URL of the interfaces tab of *owner*."""
    url_name = (
        "dcim:device_librenms_sync"
        if _object_type(owner) == "device"
        else "plugins:netbox_librenms_plugin:vm_librenms_sync"
    )
    return "http://testserver" + reverse(url_name, kwargs={"pk": owner.pk}) + "?tab=interfaces"


def interface_tab(client, owner, *, interface_name_field="ifName", server_key=SERVER_KEY, **query):
    """Render the interfaces tab of *owner* as the user's page shows it (see ``view_test_helpers.draft_tab``)."""
    return draft_tab(
        client, owner, "interfaces", server_key=server_key, interface_name_field=interface_name_field, **query
    )


def without_evidence(html):
    """Return *html* without its evidence tokens: a token holds the second in which the server signed it."""
    return re.sub(r'data-evidence="[^"]*"', "", html)


def shown_tokens(tab, *port_ids):
    """Return the ``tokens`` that a draft command of the page of *tab* states: of *port_ids*, or of every shown row."""
    keys = [str(port_id) for port_id in port_ids] or tab.rows
    return json.dumps({key: tab.rows[key]["data-evidence"] for key in keys if tab.rows[key].get("data-evidence")})


def post_draft_command(client, tab, command, *, state=None, tokens=None, **fields):
    """
    Post one draft command of the page of *tab*.

    Args:
        client (Client): A signed-in client.
        tab (SimpleNamespace): The tab of :func:`interface_tab`.
        command (str): The table attribute that carries the command URL, or the URL of a dialog.
        state (dict | None): What the page states (see ``view_test_helpers.draft_state``), or None as *tab* shows it.
        tokens (str | None): The stated tokens, or None for the ones of every shown row.
        **fields: The fields of the command.

    Returns:
        HttpResponse: The answer.

    """
    url = tab.table.get(command, command)
    tokens = shown_tokens(tab) if tokens is None else tokens
    return client.post(url, {**(state or draft_state(tab)), "tokens": tokens, **fields})


def check_rows(client, tab, port_ids, *, state="on", page=None):
    """Post one batch of row states of the page of *tab*, with the tokens that it shows; *page* is what the page states."""
    keys = [str(port_id) for port_id in port_ids]
    rows = {key: {"state": state, "token": tab.rows[key].get("data-evidence")} for key in keys}
    required = {name for key in keys for name in tab.rows[key].get("data-requires", "").split()} & tab.rows.keys()
    return post_draft_command(
        client,
        tab,
        "data-selection-url",
        state=page,
        tokens=shown_tokens(tab, *required) if required else "{}",
        assignments=json.dumps(rows),
    )


def set_auto_select(client, tab, on, *, page=None):
    """Switch "Auto-select related interfaces" of the draft of *tab*; *page* is what the page states."""
    return post_draft_command(client, tab, "data-option-url", state=page, auto_select="on" if on else "off")


def choose_member(client, tab, port_id, member_pk, *, page=None):
    """Choose the Virtual Chassis member of one row of *tab*; *page* is what the page states."""
    return post_draft_command(client, tab, "data-choice-url", state=page, row=str(port_id), value=str(member_pk))


def dialog_url(owner, dialog, *, interface_name_field="ifName", server_key=SERVER_KEY, **kwargs):
    """Return the URL of one dialog of the interfaces tab, for example ``interface_relationships``."""
    path = reverse(
        f"plugins:netbox_librenms_plugin:{dialog}",
        kwargs={"object_type": owner._meta.model_name, "pk": owner.pk, **kwargs},
    )
    return f"{path}?server_key={server_key}&interface_name_field={interface_name_field}"


def choose_vlans(client, tab, owner, port_id, scopes, *, everywhere=False, page=None, **query):
    """Save the VLAN dialog of one row of *tab* with ``{vid: scope choice}``; *page* is what the page states."""
    fields = {f"vlan_{vid}": scope for vid, scope in scopes.items()} | ({"apply_to_all": "on"} if everywhere else {})
    url = dialog_url(owner, "interface_vlans", row_key=str(port_id), **query)
    return post_draft_command(client, tab, url, state=page, **fields)


def select_interfaces(
    client,
    owner,
    port_ids,
    *,
    members=None,
    vlans=None,
    auto_select=False,
    interface_name_field="ifName",
    server_key=SERVER_KEY,
    **query,
):
    """
    Select the rows of *port_ids* in the user's draft of the interfaces tab, through its real commands.

    The choices go first, then one batch of checks with the tokens that the tab shows. A row that the tab
    does not offer is put into the draft as an earlier selection: its state changed after the user selected it.

    Args:
        client (Client): A signed-in client.
        owner (Device | VirtualMachine): The subject of the sync page.
        port_ids (Iterable[int]): The LibreNMS port IDs to select.
        members (dict[int, int] | None): The Virtual Chassis member pk to choose, by port ID.
        vlans (dict[int, dict[int, str]] | None): The VLAN scope to choose for each VID, by port ID.
        auto_select (bool): Whether the selected rows take the rows that they require.
        interface_name_field (str): The port field that names an interface.
        server_key (str): The LibreNMS server of the page.
        **query: More page query parameters.

    Returns:
        SimpleNamespace: The tab after the selection (see :func:`interface_tab`).

    """
    query |= {"interface_name_field": interface_name_field, "server_key": server_key}
    tab = interface_tab(client, owner, **query)
    answered(set_auto_select(client, tab, auto_select))
    for port_id, member in (members or {}).items():
        answered(choose_member(client, interface_tab(client, owner, **query), port_id, member))
    for port_id, scopes in (vlans or {}).items():
        tab = interface_tab(client, owner, **query)
        answered(
            choose_vlans(
                client, tab, owner, port_id, scopes, interface_name_field=interface_name_field, server_key=server_key
            )
        )
    tab = interface_tab(client, owner, **query)
    keys = [str(port_id) for port_id in port_ids]
    offered = [key for key in keys if tab.rows.get(key, {}).get("data-evidence")]
    if offered:
        answered(check_rows(client, tab, offered))
    if earlier := [key for key in keys if key not in offered]:
        _select_earlier(client, owner, earlier, interface_name_field, server_key)
    return interface_tab(client, owner, **query)


def answered(response):
    """Assert that a draft command was applied, and return its answer."""
    assert response.status_code in (200, 204), (response.status_code, response.content)
    return response


def _select_earlier(client, owner, row_keys, interface_name_field, server_key):
    """Select rows without a token, as a selection from before a change that took their operation away."""
    draft = stored_draft(client, owner, server_key, interface_name_field)
    draft.assign(draft.draft_id, draft.revision, {key: Assignment(Intent.ON, None) for key in row_keys})


def interface_sync_url(owner, *, interface_name_field="ifName"):
    """Return the URL that the interface sync form of *owner* posts to."""
    path = reverse(
        "plugins:netbox_librenms_plugin:sync_selected_interfaces",
        kwargs={"object_type": _object_type(owner), "object_id": owner.pk},
    )
    return f"{path}?interface_name_field={interface_name_field}"


def submit_interfaces(
    client,
    owner,
    tab,
    *,
    htmx=True,
    page=None,
    exclude_columns=("vlans", "mac_address"),
    interface_name_field="ifName",
    server_key=SERVER_KEY,
    port_ids=None,
    **fields,
):
    """
    Post the bulk sync of the page of *tab*; *page* is what the page states, or None as *tab* shows it.

    It asserts that the sync writes no interface of another row than the ones of *port_ids*. None stands for the row
    of ``sync_one``, or for the rows that the page shows as selected: a test that writes other rows names them.
    """
    data = {
        "server_key": server_key,
        "exclude_columns": list(exclude_columns),
        **(page or draft_state(tab)),
        **fields,
    }
    headers = {"HTTP_REFERER": sync_page(owner), **({"HTTP_HX_REQUEST": "true"} if htmx else {})}
    if port_ids is None:
        port_ids = [fields["sync_one"]] if "sync_one" in fields else json.loads(data["checked"])
    response = client.post(interface_sync_url(owner, interface_name_field=interface_name_field), data, **headers)
    _assert_writes_only(response, owner, {str(port_id) for port_id in port_ids}, server_key)
    return response


def stored_draft(client, owner, server_key=SERVER_KEY, interface_name_field="ifName"):
    """Return the user's draft of the interfaces tab of *owner*, or None without a snapshot."""
    snapshot = source_cache.read(owner, Resource.INTERFACES, server_key)
    if snapshot is None:
        return None
    request = make_request("get", {"interface_name_field": interface_name_field}, user=get_user(client))
    return INTERFACE_DRAFT.open(request, owner, server_key, snapshot)


def _assert_writes_only(response, owner, row_keys, server_key):
    """Assert that the request wrote only the interfaces of *row_keys*, and the type of an interface that one links to."""
    from virtualization.models import VMInterface

    model = VMInterface if _object_type(owner) == "virtualmachine" else Interface
    changes = ObjectChange.objects.filter(
        request_id=response.wsgi_request.id, changed_object_type=ContentType.objects.get_for_model(model)
    )
    written = model.objects.filter(pk__in=changes.values("changed_object_id"))
    other = {interface.pk for interface in written if str(read_mapping(interface).own_id(server_key)) not in row_keys}
    # A link of a named row can give its aggregate, parent or bridge the type that the link needs.
    relations = [field.name for field in model._meta.fields if field.name in ("lag", "parent", "bridge")]
    linked = {
        getattr(source, f"{relation}_id")
        for relation in relations
        for source in model.objects.filter(**{f"{relation}__in": other})
        if str(read_mapping(source).own_id(server_key)) in row_keys
    }
    # NetBox renames the channel children of an interface that the sync renamed.
    channels = {interface.pk for interface in written if getattr(interface, "channel_id", None) is not None}
    assert other <= linked | channels


def sync_interface_row(client, owner, port_id, *, htmx=True, exclude_columns=("vlans", "mac_address"), **query):
    """Press the Sync button of one row of the interfaces tab: it posts the row, its token and the draft of the page."""
    tab = interface_tab(client, owner, **query)
    return submit_interfaces(
        client,
        owner,
        tab,
        htmx=htmx,
        page=row_action_fields(tab, str(port_id)),
        exclude_columns=exclude_columns,
        interface_name_field=query.get("interface_name_field", "ifName"),
        sync_one=str(port_id),
    )


def post_interface_sync(
    client,
    owner,
    port_ids,
    *,
    htmx,
    exclude_columns=("vlans", "mac_address"),
    interface_name_field="ifName",
    members=None,
    vlans=None,
    auto_select=False,
    taken=(),
    server_key=SERVER_KEY,
    **fields,
):
    """
    Select *port_ids* through the draft (see :func:`select_interfaces`), then post the bulk sync of the interfaces tab.

    With *auto_select*, *taken* names every row that the selected rows may take along. *fields* are more fields of
    the submit.
    """
    tab = select_interfaces(
        client,
        owner,
        port_ids,
        members=members,
        vlans=vlans,
        auto_select=auto_select,
        interface_name_field=interface_name_field,
        server_key=server_key,
    )
    return submit_interfaces(
        client,
        owner,
        tab,
        htmx=htmx,
        exclude_columns=exclude_columns,
        interface_name_field=interface_name_field,
        server_key=server_key,
        port_ids=[*port_ids, *taken],
        **fields,
    )


def count_sync_attempts(monkeypatch):
    """
    Count sync attempts at the owner lock, which each attempt takes once.

    Returns:
        SimpleNamespace: ``count`` is the number of attempts. Set ``before_retry`` to a callable
            that runs when the second attempt starts.

    """
    real_lock = SyncInterfacesView._lock_selected_device_targets
    state = SimpleNamespace(count=0, before_retry=None)

    def counting_lock(self, obj):
        state.count += 1
        if state.count == 2 and state.before_retry is not None:
            state.before_retry()
        return real_lock(self, obj)

    monkeypatch.setattr(SyncInterfacesView, "_lock_selected_device_targets", counting_lock)
    return state


def written_port_ids(response):
    """Return the LibreNMS port ID of every device interface that the request of *response* created or changed."""
    changes = ObjectChange.objects.filter(
        request_id=response.wsgi_request.id, changed_object_type=ContentType.objects.get_for_model(Interface)
    )
    written = Interface.objects.filter(pk__in=changes.values("changed_object_id"))
    return {read_mapping(interface).own_id(SERVER_KEY) for interface in written}


def assert_try_again_answer(response, device, htmx, message):
    """Assert the one visible answer the middleware gives for a lock conflict."""
    if htmx:
        assert response.status_code == 200
        assert response["HX-Reswap"] == "none"
        assert json.loads(response["HX-Trigger"]) == {REQUEST_FAILED_EVENT: None}
        assert message in response.content.decode()
        assert messages_on(response.wsgi_request) == []
    else:
        assert response.status_code == 302
        assert response["Location"] == sync_page(device)
        assert messages_on(response.wsgi_request) == [("error", message)]
