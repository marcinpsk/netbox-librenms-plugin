"""Seed the interface snapshot and post the interface sync as the browser does, for end-to-end sync tests."""

import json
import re
from types import SimpleNamespace

from core.models import ObjectChange
from dcim.models import Interface
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from netbox_librenms_plugin.assessment.interfaces import InterfaceChoices, plan_interface_rows
from netbox_librenms_plugin.interface_rules import InterfaceRuleMatcher
from netbox_librenms_plugin.interface_state import load_interface_state
from netbox_librenms_plugin.middleware import REQUEST_FAILED_EVENT
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.sync_view_scope import SyncViewScope
from netbox_librenms_plugin.tests.conftest import make_interface, make_superuser
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import interface_rows, seed_interfaces_snapshot
from netbox_librenms_plugin.tests.view_test_helpers import messages_on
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


def dialog_url(owner, dialog, *, interface_name_field="ifName", server_key=SERVER_KEY, **kwargs):
    """Return the URL of one dialog of the interfaces tab, for example ``interface_relationships``."""
    path = reverse(
        f"plugins:netbox_librenms_plugin:{dialog}",
        kwargs={"object_type": owner._meta.model_name, "pk": owner.pk, **kwargs},
    )
    return f"{path}?server_key={server_key}&interface_name_field={interface_name_field}"


def shown_vlan_choices(client, owner, *, interface_name_field="ifName"):
    """Return the VLAN scope that the interfaces tab of *owner* submits for each VID, by form field."""
    page = client.get(f"{sync_page(owner)}&server_key={SERVER_KEY}&interface_name_field={interface_name_field}")
    fields = re.findall(
        r'<input type="hidden" name="(vlan_group_[^"]+)" value="([^"]*)"([^>]*)>', page.content.decode()
    )
    # A disabled field submits nothing: the VID has no single scope and the user chose none.
    return {name: value for name, value, attributes in fields if "disabled" not in attributes}


def post_interface_sync(
    client,
    owner,
    port_ids,
    *,
    htmx,
    exclude_columns=("vlans", "mac_address"),
    interface_name_field="ifName",
    extra=None,
):
    """Post the interface sync form of *owner* for *port_ids*; *extra* adds form fields such as a row's target device."""
    url = (
        reverse(
            "plugins:netbox_librenms_plugin:sync_selected_interfaces",
            kwargs={"object_type": _object_type(owner), "object_id": owner.pk},
        )
        + f"?interface_name_field={interface_name_field}"
    )
    headers = {"HTTP_REFERER": sync_page(owner)}
    if htmx:
        headers["HTTP_HX_REQUEST"] = "true"
    data = {
        "server_key": SERVER_KEY,
        "select": [str(port_id) for port_id in port_ids],
        "exclude_columns": list(exclude_columns),
        **(extra or {}),
    }
    return client.post(url, data, **headers)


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
