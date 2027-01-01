"""
The confirmation contract of every registered (resource, action).

Each scenario mints its token through the real assessment entry point, changes one fact in the real
database or source snapshot, and submits the token to the real applying route over HTTP. A refused
submit leaves every domain table as it was.
"""

import dataclasses
import importlib
import json
import pkgutil
import re
import time
import typing

import pytest
from dcim.models import Device, Interface, VirtualChassis
from django.core import signing
from django.urls import reverse
from ipam.models import VLAN, VRF, IPAddress, VLANGroup

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin.assessment.interfaces import InterfaceRowSync
from netbox_librenms_plugin.models import InterfaceTypeMapping
from netbox_librenms_plugin.tests import link_intent_helpers as links
from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    make_device,
    make_interface,
    make_virtual_chassis_members,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    bound_interface,
    interface_tab,
    post_draft_command,
    submit_interfaces,
    sync_port,
)
from netbox_librenms_plugin.sync_rows import IP_DRAFT, signed_operation
from netbox_librenms_plugin.tests.mapping_fixtures import mapping_summary, seed_mapping, seed_quarantined, seed_unmapped
from netbox_librenms_plugin.tests.source_snapshot_helpers import (
    ip_address_row,
    port_pair,
    port_vlans,
    seed_interfaces_snapshot,
    seed_ip_snapshot,
)
from netbox_librenms_plugin.tests.view_test_helpers import (
    acknowledged,
    domain_state,
    draft_state,
    grant,
    ip_tab,
    make_user_with_perms,
)
from netbox_librenms_plugin.tests.vlan_intent_helpers import chosen_token, message_texts, seed_vlans, sync, tab_tokens

SERVERS = {
    "default": {"librenms_url": "https://librenms.example.com", "api_token": "test-token"},
    "other": {"librenms_url": "https://other-librenms.example.com", "api_token": "test-token"},
}
VLAN_PERMISSIONS = [("view", Device), ("view", VLAN), ("view", VLANGroup), ("add", VLAN), ("change", VLAN)]
# One message names every VLAN of a refused group.
_STALE = re.compile(r"^(VLAN \d+(?:, VLAN \d+)*): .*\(([^)]*)\)")
_INTERFACE_STALE = re.compile(r"^[^:]+: .*\(([^)]*)\)")
_IP_STALE = re.compile(r"^IP address (\S+): .*\(([^)]*)\)")


class _Clock:
    """Stand in for the time module that django.core.signing reads, at a time the test sets."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


class _VLANScenario:
    """One device whose source snapshot holds VID 100 and VID 200, one VLAN group, and a user who may sync."""

    resource = intent.Resource.VLAN
    permissions = VLAN_PERMISSIONS
    vid = 100
    confirm = False

    def __init__(self, tag, client, settings, librenms_server):
        self.tag = tag
        self.client = client
        self.device = seed_mapping(make_device(f"contract-{tag}"), "default", own=42)
        seed_mapping(self.device, "other", own=42)
        self.group = VLANGroup.objects.create(name=f"contract-{tag}", slug=f"contract-{tag}")
        self.group_pk = self.group.pk
        self.user = make_user_with_perms(f"contract-{tag}", VLAN_PERMISSIONS)
        self.source_name = "users"
        self.seed()
        client.force_login(self.user)
        self.arrange()

    def seed(self, device=None, server_key="default", rows=None):
        rows = (
            rows
            if rows is not None
            else [
                {"vlan_vlan": self.vid, "vlan_name": self.source_name},
                {"vlan_vlan": 200, "vlan_name": "printers"},
            ]
        )
        seed_vlans(device or self.device, rows, server_key)

    def submit(self, tokens, *, subject=None, server_key="default"):
        return sync(self.client, subject or self.device, tokens, confirm=self.confirm, server_key=server_key)

    def stale_paths(self, response):
        return _stale_paths(response, self.vid)

    def other_subject(self):
        other = seed_mapping(make_device(f"other-subject-{self.tag}"), "default", own=43)
        self.seed(device=other)
        return other

    def prepare_server(self, server_key):
        self.seed(server_key=server_key)

    def legacy_tokens(self):
        legacy = signing.dumps(
            {
                "vid": self.vid,
                "object_type": "device",
                "object_pk": str(self.device.pk),
                "server_key": "default",
                "target_group_id": self.group.pk,
                "proposed_name": self.source_name,
            },
            salt="netbox_librenms_plugin.vlan_conflict",
            compress=True,
        )
        return [legacy, f"vlan:{legacy}"]

    def change_source_name(self):
        self.source_name = "staff"
        self.seed()

    def change_name_rule(self):
        from netbox_librenms_plugin.models import NormalizationRule

        NormalizationRule.objects.create(
            scope=NormalizationRule.SCOPE_VLAN_NAME, match_pattern=r"^users$", replacement="people"
        )

    def remove_source_row(self):
        self.seed(rows=[{"vlan_vlan": 200, "vlan_name": "printers"}])

    def change_other_source_row(self):
        self.seed(rows=[{"vlan_vlan": self.vid, "vlan_name": self.source_name}, {"vlan_vlan": 200, "vlan_name": "x"}])

    def add_unrelated_vlan(self):
        VLAN.objects.create(vid=300, group=self.group, name="unrelated", status="active")

    def revoke(self, action):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user, actions=[action], object_types__model="vlan").delete()


class _VLANCreateScenario(_VLANScenario):
    """No VLAN holds VID 100; the operator chose the group, so the token comes from the row with that choice."""

    action = "create"
    relevant = {
        "target_appears": "assumptions.target",
        "source_name": "effects.name",
        "name_rule": "effects.name",
        "source_row_gone": "source.row",
    }
    unrelated = ("unrelated_vlan", "other_source_row", "group_description", "same_vid_in_another_scope")
    target_gone_path = "target.group"
    revoked = "add"

    def arrange(self):
        pass

    def mint(self):
        return chosen_token(self.client, self.device, self.vid, self.group)

    def applied(self):
        return VLAN.objects.filter(vid=self.vid, group_id=self.group_pk, name=self.source_name).exists()

    def change(self, name):
        if name == "target_appears":
            VLAN.objects.create(vid=self.vid, group=self.group, name="concurrent", status="active")
        elif name == "source_name":
            self.change_source_name()
        elif name == "name_rule":
            self.change_name_rule()
        elif name == "source_row_gone":
            self.remove_source_row()
        elif name == "unrelated_vlan":
            self.add_unrelated_vlan()
        elif name == "other_source_row":
            self.change_other_source_row()
        elif name == "group_description":
            VLANGroup.objects.filter(pk=self.group.pk).update(description="changed")
        elif name == "same_vid_in_another_scope":
            VLAN.objects.create(vid=self.vid, name="global", status="active")
        else:
            raise AssertionError(name)

    def remove_target(self):
        self.group.delete()


class _VLANUpdateScenario(_VLANScenario):
    """The group holds VID 100 under another name; the tab offers the rename, which the disclosure confirms."""

    action = "update"
    confirm = True
    relevant = {
        "renamed_in_netbox": "assumptions.target.name",
        "source_name": "effects.name",
        "moved_to_another_group": "assumptions.target",
        "source_row_gone": "source.row",
    }
    unrelated = ("description", "unrelated_vlan", "other_source_row")
    target_gone_path = "assumptions.target"
    revoked = "change"

    def arrange(self):
        self.vlan = VLAN.objects.create(vid=self.vid, group=self.group, name="old name", status="active")
        self.vlan_pk = self.vlan.pk

    def mint(self):
        return tab_tokens(self.client, self.device)[self.vid]

    def applied(self):
        return VLAN.objects.filter(pk=self.vlan_pk, name=self.source_name).exists()

    def change(self, name):
        if name == "renamed_in_netbox":
            VLAN.objects.filter(pk=self.vlan.pk).update(name="renamed")
        elif name == "source_name":
            self.change_source_name()
        elif name == "moved_to_another_group":
            other = VLANGroup.objects.create(name=f"moved-{self.tag}", slug=f"moved-{self.tag}")
            VLAN.objects.filter(pk=self.vlan.pk).update(group=other)
        elif name == "source_row_gone":
            self.remove_source_row()
        elif name == "description":
            VLAN.objects.filter(pk=self.vlan.pk).update(description="changed")
        elif name == "unrelated_vlan":
            self.add_unrelated_vlan()
        elif name == "other_source_row":
            self.change_other_source_row()
        else:
            raise AssertionError(name)

    def remove_target(self):
        self.vlan.delete()


class _LinkScenario:
    """An unlinked device whose primary IP the LibreNMS fake matches as device 7100, and a user who may link it."""

    resource = intent.Resource.MAPPING_LIFECYCLE
    action = "link"
    permissions = [("view", Device), ("change", Device)]
    librenms_id = 7100
    relevant = {
        "primary_ip_changed": "assumptions.inputs.primary_ip4.address",
        "another_object_took_the_id": "assumptions.refusal",
        "linked_meanwhile": "assumptions.own_id",
        "stored_value_invalid": "assumptions.linkable",
        "server_url_changed": "assumptions.instance",
    }
    unrelated = ("name_changed", "description_changed", "another_id_taken", "other_server_linked")
    target_gone_path = "assumptions.inputs.primary_ip4"
    revoked = "change"

    def __init__(self, tag, client, settings, librenms_server):
        self.tag = tag
        self.client = client
        self.server = librenms_server
        self.settings = settings
        url = librenms_server.url
        configure_librenms_servers(
            settings, {key: {"librenms_url": url, "api_token": "test-token"} for key in ("default", "other")}
        )
        self.device = make_device(f"contract-{tag}")
        self.ip = links.give_primary_ip(self.device, "198.51.100.10/24")
        links.register_match(librenms_server, "198.51.100.10", self.librenms_id)
        self.user = make_user_with_perms(f"contract-{tag}", self.permissions)
        client.force_login(self.user)

    def mint(self):
        return links.page_token(self.client, self.device)

    def submit(self, tokens, *, subject=None, server_key="default"):
        return links.link(self.client, subject or self.device, tokens, server_key=server_key)

    def applied(self):
        self.device.refresh_from_db()
        return mapping_summary(self.device).get("default", {}).get("own") == self.librenms_id

    def stale_paths(self, response):
        return links.stale_paths(response, self.device.name)

    def change(self, name):
        from ipam.models import IPAddress

        if name == "primary_ip_changed":
            IPAddress.objects.filter(pk=self.ip.pk).update(address="198.51.100.11/24")
        elif name == "another_object_took_the_id":
            seed_mapping(make_device(f"owner-{self.tag}"), "default", own=self.librenms_id)
        elif name == "linked_meanwhile":
            seed_mapping(Device.objects.get(pk=self.device.pk), "default", own=self.librenms_id + 1)
        elif name == "stored_value_invalid":
            seed_quarantined(Device.objects.get(pk=self.device.pk))
        elif name == "server_url_changed":
            # The same server key now names another LibreNMS instance, which never matched the device.
            servers = {"default": "https://librenms-replaced.example.test", "other": self.server.url}
            configure_librenms_servers(
                self.settings, {key: {"librenms_url": url, "api_token": "test-token"} for key, url in servers.items()}
            )
        elif name == "name_changed":
            Device.objects.filter(pk=self.device.pk).update(name=f"renamed-{self.tag}")
            self.device.name = f"renamed-{self.tag}"
        elif name == "description_changed":
            Device.objects.filter(pk=self.device.pk).update(description="changed")
        elif name == "another_id_taken":
            seed_mapping(make_device(f"unrelated-{self.tag}"), "default", own=self.librenms_id + 2)
        elif name == "other_server_linked":
            seed_mapping(Device.objects.get(pk=self.device.pk), "other", own=self.librenms_id)
        else:
            raise AssertionError(name)

    def remove_target(self):
        self.ip.delete()

    def revoke(self, action):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user, actions=[action], object_types__model="device").delete()

    def other_subject(self):
        other = make_device(f"other-subject-{self.tag}")
        links.give_primary_ip(other, "198.51.100.20/24")
        links.register_match(self.server, "198.51.100.20", self.librenms_id + 3)
        return other

    def prepare_server(self, server_key):
        pass

    def legacy_tokens(self):
        legacy = signing.dumps(
            {"object_pk": self.device.pk, "librenms_id": self.librenms_id, "server_key": "default"},
            salt="netbox_librenms_plugin.librenms_id",
            compress=True,
        )
        return [legacy, f"mapping_lifecycle:{legacy}"]


class _HostChangeScenario:
    """A device linked on two servers, with a port on one interface, and a user who may change it and its interfaces."""

    resource = intent.Resource.MAPPING_LIFECYCLE
    permissions = [(action, model) for model in (Device, Interface) for action in ("view", "change")]
    relevant = {
        "port_changed": "effects.interfaces.digest",
        "interface_added": "effects.interfaces.count",
        "oob_changed": "assumptions.entry.oob_id",
        "stored_value_invalid": "assumptions.scoped",
    }
    unrelated = ("name_changed", "description_changed", "other_server_port", "port_outside_the_scope")
    target_gone_path = "effects.interfaces.count"
    revoked = "change"
    # The new ID that the change stores; an unlink has none.
    claimed = None

    def __init__(self, tag, client, settings, librenms_server):
        self.tag = tag
        self.client = client
        configure_librenms_servers(
            settings, {key: {"librenms_url": librenms_server.url, "api_token": "test-token"} for key in SERVERS}
        )
        self.device = self.linked(f"contract-{tag}")
        if self.claimed is not None:
            librenms_server.register_device_row(self.claimed, self.claimed)
        self.interface = make_interface(self.device, "eth0")
        seed_mapping(self.interface, "default", own=7400)
        self.user = make_user_with_perms(f"contract-{tag}", self.permissions)
        client.force_login(self.user)

    @staticmethod
    def linked(name):
        device = seed_mapping(make_device(name), "default", own=7200, save=False)
        seed_mapping(device, "default", oob=7201, oob_type="idrac", save=False)
        return seed_mapping(device, "other", own=7300)

    def submit(self, tokens, *, subject=None, server_key="default"):
        subject = subject or self.device
        return self.client.post(links.lifecycle_url(subject), {"server_key": server_key, intent.FIELD: list(tokens)})

    def stale_paths(self, response):
        return links.stale_paths(response, self.device.name)

    def entry(self):
        return mapping_summary(Device.objects.get(pk=self.device.pk)).get("default", {})

    def change(self, name):
        if name == "port_changed":
            seed_mapping(Interface.objects.get(pk=self.interface.pk), "default", own=7401)
        elif name == "interface_added":
            seed_mapping(make_interface(self.device, "eth1"), "default", own=7402)
        elif name == "oob_changed":
            seed_mapping(Device.objects.get(pk=self.device.pk), "default", oob=7202, oob_type="ilo")
        elif name == "stored_value_invalid":
            seed_quarantined(Device.objects.get(pk=self.device.pk))
        elif name == "another_object_took_the_id":
            seed_mapping(make_device(f"owner-{self.tag}"), "default", own=self.claimed)
        elif name == "name_changed":
            Device.objects.filter(pk=self.device.pk).update(name=f"renamed-{self.tag}")
            self.device.name = f"renamed-{self.tag}"
        elif name == "description_changed":
            Device.objects.filter(pk=self.device.pk).update(description="changed")
        elif name == "other_server_port":
            seed_mapping(Interface.objects.get(pk=self.interface.pk), "other", own=7403)
        elif name == "port_outside_the_scope":
            seed_mapping(make_interface(make_device(f"outside-{self.tag}"), "eth0"), "default", own=7404)
        else:
            raise AssertionError(name)

    def remove_target(self):
        self.interface.delete()

    def revoke(self, action):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user, actions=[action], object_types__model="device").delete()

    def other_subject(self):
        return self.linked(f"other-subject-{self.tag}")

    def prepare_server(self, server_key):
        pass

    def legacy_tokens(self):
        legacy = signing.dumps(
            {"object_pk": self.device.pk, "server_key": "default"}, salt="netbox_librenms_plugin.unlink", compress=True
        )
        return [legacy, f"mapping_lifecycle:{legacy}"]


class _UnlinkScenario(_HostChangeScenario):
    """The Unlink action of the sync page offers the unlink of the default server."""

    action = "unlink"

    def mint(self):
        return links.offered_token(links.unlink_page(self.client, self.device))

    def applied(self):
        return mapping_summary(Device.objects.get(pk=self.device.pk)) == {"other": {"own": 7300}}


class _RelinkScenario(_HostChangeScenario):
    """The mapping editor offers the replacement of the own ID 7200 with 7210."""

    action = "relink"
    claimed = 7210
    relevant = {**_HostChangeScenario.relevant, "another_object_took_the_id": "assumptions.refusal"}

    def mint(self):
        return links.offered_token(links.edit_mapping(self.client, self.device, own_id=str(self.claimed)))

    def applied(self):
        return self.entry().get("own") == self.claimed


class _ChangeOOBScenario(_HostChangeScenario):
    """The mapping editor offers the replacement of the OOB controller 7201 with 7211."""

    action = "change_oob"
    claimed = 7211
    relevant = {**_HostChangeScenario.relevant, "another_object_took_the_id": "assumptions.refusal"}

    def mint(self):
        typed = {"oob_id": str(self.claimed), "oob_type": "ilo"}
        return links.offered_token(links.edit_mapping(self.client, self.device, **typed))

    def applied(self):
        return self.entry().get("oob") == self.claimed


class _IPRowScenario:
    """
    A linked device whose IP snapshot holds two rows, and a user who may sync IP addresses and create interfaces.

    The approved row names port 7910, which no interface holds: the sync creates interface eth10 for it. The
    other row's port 7920 is bound to eth20. A row with no interface and a standalone subject signs neither
    an interface nor an owner, so another subject with the same snapshot offers the same operation.
    """

    resource = intent.Resource.IP_ADDRESS
    action = "sync_row"
    permissions = [
        ("view", Device),
        ("view", Interface),
        ("add", Interface),
        ("change", Interface),
        ("view", IPAddress),
        ("add", IPAddress),
        ("change", IPAddress),
        ("view", VRF),
    ]
    row = "198.18.90.10/24"
    other_row = "198.18.90.20/24"
    relevant = {
        "address_appears": "assumptions.addresses",
        "interface_appears": "assumptions.interface",
        "port_renamed": "assumptions.interface_name",
        "source_row_gone": "row.unavailable",
    }
    unrelated = ("other_row_address", "interface_description", "unrelated_address")
    target_gone_path = "assumptions.interface_name"
    revoked = "add"

    def __init__(self, tag, client, settings, librenms_server):
        self.tag = tag
        self.client = client
        self.device = self.linked(f"contract-{tag}")
        self.user = make_user_with_perms(f"contract-{tag}", self.permissions)
        client.force_login(self.user)

    def linked(self, name, server_key="default"):
        device = seed_mapping(make_device(name), server_key, own=42)
        seed_mapping(make_interface(device, "eth20", iface_type="1000base-t"), server_key, own=7920)
        self.seed(device, server_key)
        return device

    def seed(self, device=None, server_key="default", rows=None, ports=None):
        rows = rows if rows is not None else [("198.18.90.10", 7910), ("198.18.90.20", 7920)]
        ports = ports if ports is not None else {7910: "eth10", 7920: "eth20"}
        seed_ip_snapshot(
            device or self.device,
            [ip_address_row(address, port_id) for address, port_id in rows],
            [
                {"port_id": port_id, "ifName": name, "ifDescr": name, "ifType": "ethernetCsmacd", "ifSpeed": 10**9}
                for port_id, name in ports.items()
            ],
            server_key=server_key,
        )

    def mint(self):
        return ip_tab(self.client, self.device).rows[self.row]["data-evidence"]

    def submit(self, tokens, *, subject=None, server_key="default"):
        """Select the tokens' rows in the subject's draft as the page does, then submit the draft."""
        subject = subject or self.device
        tab = ip_tab(self.client, subject, server_key=server_key)
        assignments = {}
        for token in tokens:
            operation = signed_operation(token, IP_DRAFT.policy)
            key = operation.identity.row if operation is not None else self.row
            # A repeated token goes to the other row, as a forged page could post it.
            assignments[self.other_row if key in assignments else key] = {"state": "on", "token": token}
        state = draft_state(tab)
        if assignments:
            selected = self.client.post(
                tab.table["data-selection-url"], {**state, "assignments": json.dumps(assignments)}
            )
            if selected.status_code != 204:
                return selected
            state = acknowledged(tab, selected, assignments)
        return self.client.post(
            reverse(
                "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
                kwargs={"object_type": "device", "pk": subject.pk},
            ),
            {
                "server_key": server_key,
                **state,
                "create-missing-interfaces-toggle": "on",
            },
        )

    def applied(self):
        return IPAddress.objects.filter(
            address=self.row, interface__device=self.device, interface__name="eth10"
        ).exists()

    def stale_paths(self, response):
        return {
            path
            for text in message_texts(response)
            if (match := _IP_STALE.match(text)) and match.group(1) == self.row
            for path in match.group(2).split(", ")
        }

    def change(self, name):
        if name == "address_appears":
            IPAddress.objects.create(address=self.row, status="active")
        elif name == "interface_appears":
            seed_mapping(make_interface(self.device, "eth10", iface_type="1000base-t"), "default", own=7910)
        elif name == "port_renamed":
            self.seed(ports={7910: "eth11", 7920: "eth20"})
        elif name == "source_row_gone":
            self.seed(rows=[("198.18.90.20", 7920)])
        elif name == "other_row_address":
            IPAddress.objects.create(address=self.other_row, status="active")
        elif name == "interface_description":
            Interface.objects.filter(device=self.device, name="eth20").update(description="changed")
        elif name == "unrelated_address":
            IPAddress.objects.create(address="198.18.91.10/24", status="active")
        else:
            raise AssertionError(name)

    def remove_target(self):
        # The port record that the created interface comes from leaves the snapshot.
        self.seed(ports={7920: "eth20"})

    def revoke(self, action):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user, actions=[action], object_types__model="ipaddress").delete()

    def other_subject(self):
        other = self.linked(f"other-subject-{self.tag}")
        # The other subject offers the same operation for the row, so only the subject check can refuse the token.
        assert signed_operation(
            ip_tab(self.client, other).rows[self.row]["data-evidence"], IP_DRAFT.policy
        ) == signed_operation(self.mint(), IP_DRAFT.policy)
        return other

    def prepare_server(self, server_key):
        seed_mapping(self.device, server_key, own=42)
        seed_mapping(Interface.objects.get(device=self.device, name="eth20"), server_key, own=7920)
        self.seed(server_key=server_key)

    def legacy_tokens(self):
        legacy = signing.dumps(
            {
                "subject": ["dcim.device", self.device.pk],
                "server": "default",
                "row": self.row,
                "vrf": None,
                "status": "sync",
                "addresses": [],
                "interface": None,
                "selectable": True,
            },
            salt="netbox_librenms_plugin.selection_evidence.ipaddresses",
            compress=True,
        )
        return [legacy, f"ip_address:{legacy}"]


class _InterfaceRowScenario:
    """
    A device whose snapshot binds port 7910 to interface eth10, and a user who may sync interfaces.

    The interface differs from the port in its MTU, so an applied sync shows.
    """

    resource = intent.Resource.INTERFACE
    action = "sync_row"
    permissions = [
        ("view", Device),
        ("view", Interface),
        ("add", Interface),
        ("change", Interface),
        ("view", VLAN),
        ("view", VLANGroup),
    ]
    row = "7910"
    relevant = {
        "other_role": "identity.role",
        "interface_of_other_member": "choices.pk",
        "interface_replaced": "assumptions.target.pk",
        "interface_gone": "assumptions.target",
        "interface_renamed": "assumptions.target.name",
        "interface_unbound": "assumptions.target.port_id",
        "port_renamed": "effects.name.value",
        "port_type": "effects.type",
        "port_speed": "effects.speed",
        "port_alias": "effects.description",
        "port_mtu": "effects.mtu",
        "port_disabled": "effects.enabled",
        "port_mac": "effects.mac_address",
        "port_without_mode": "effects.mode",
        "vlan_removed": "effects.vlans",
        "aggregate_appears": "effects.lag.port_id",
        "parent_appears": "effects.parent.port_id",
        "bridge_appears": "effects.bridge.port_id",
        "source_row_gone": "row.unavailable",
    }
    unrelated = ("other_row_mtu", "interface_mtu", "unrelated_vlan")
    target_gone_path = "assumptions.target"
    revoked = "add"

    def __init__(self, tag, client, settings, librenms_server):
        self.tag = tag
        self.client = client
        self.device = make_device(f"contract-{tag}")
        self.vlan = VLAN.objects.create(vid=100, name="users", status="active")
        self.interface = self.linked(self.device)
        self.user = make_user_with_perms(f"contract-{tag}", self.permissions)
        client.force_login(self.user)

    def linked(self, device, server_key="default"):
        seed_mapping(device, server_key, own=42)
        interface = make_interface(device, "eth10", iface_type="1000base-t")
        interface.mtu = 9000
        seed_mapping(interface, server_key, own=7910)
        self.seed(device, server_key)
        return interface

    def ports(self, name="eth10", **fields):
        port = sync_port(7910, name, mac="00:00:5e:00:53:10", **port_vlans("access", 100))
        return [{**port, **fields}, sync_port(7920, "eth20")]

    def seed(self, subject=None, server_key="default", ports=None, **fields):
        seed_interfaces_snapshot(subject or self.device, ports or self.ports(), server_key=server_key, **fields)

    def mint(self):
        return interface_tab(self.client, self.device).rows[self.row]["data-evidence"]

    def submit(self, tokens, *, subject=None, server_key="default"):
        """Select the tokens' rows in the subject's draft as the page does, then submit the draft."""
        subject = subject or self.device
        tab = interface_tab(self.client, subject, server_key=server_key)
        assignments = {}
        for token in tokens:
            # A repeated token goes to the other row, as a forged page could post it.
            assignments["7920" if self.row in assignments else self.row] = {"state": "on", "token": token}
        state = draft_state(tab)
        if assignments:
            selected = post_draft_command(
                self.client, tab, "data-selection-url", tokens="{}", assignments=json.dumps(assignments)
            )
            if selected.status_code != 200:
                return selected
            state = draft_state(
                tab,
                revision=selected["X-Draft-Revision"],
                checked=selected.json()["checked"],
                hidden_rows=selected["X-Draft-Hidden-Rows"],
            )
        return submit_interfaces(self.client, subject, tab, page=state, exclude_columns=(), server_key=server_key)

    def applied(self):
        return self.device.interfaces.filter(name="eth10", mtu=1500).exists()

    def stale_paths(self, response):
        return {
            path
            for text in message_texts(response)
            if (match := _INTERFACE_STALE.match(text))
            for path in match.group(1).split(", ")
        }

    def change(self, name):
        def paired(name, if_type, port_name="eth10", **fields):
            ports = [*self.ports(port_name), sync_port(7930, name, if_type=if_type)]
            return {"ports": ports, "port_stack": [port_pair(7910, 7930)], **fields}

        reseeds = {
            "other_role": lambda: {"ports": [self.ports()[1]], "oob_ports": [self.ports()[0]]},
            "port_renamed": lambda: {"ports": self.ports("eth11")},
            "port_type": lambda: {"ports": self.ports(ifType="ieee8023adLag")},
            "port_speed": lambda: {"ports": self.ports(ifSpeed=10**10)},
            "port_alias": lambda: {"ports": self.ports(ifAlias="uplink")},
            "port_mtu": lambda: {"ports": self.ports(ifMtu=1400)},
            "port_disabled": lambda: {"ports": self.ports(ifAdminStatus="down")},
            "port_mac": lambda: {"ports": self.ports(ifPhysAddress="00:00:5e:00:53:11")},
            "port_without_mode": lambda: {"ports": self.ports(**port_vlans())},
            "aggregate_appears": lambda: paired("po1", "ieee8023adLag"),
            "parent_appears": lambda: paired("eth1", "ethernetCsmacd", port_name="eth1.10"),
            "bridge_appears": lambda: paired("br0", "bridge", device={"os": "linux"}),
            "source_row_gone": lambda: {"ports": [self.ports()[1]]},
            "other_row_mtu": lambda: {"ports": [self.ports()[0], sync_port(7920, "eth20", ifMtu=1400)]},
        }
        if name == "other_role":
            seed_mapping(self.device, "default", oob=43)
        if name in reseeds:
            self.seed(**reseeds[name]())
        elif name == "interface_of_other_member":
            _chassis, (_master, member) = make_virtual_chassis_members(f"contract-{self.tag}")
            VirtualChassis.objects.filter(pk=member.virtual_chassis_id).update(master=self.device)
            Device.objects.filter(pk=self.device.pk).update(virtual_chassis=member.virtual_chassis, vc_position=9)
            Interface.objects.filter(pk=self.interface.pk).update(device=member)
            self.seed()
        elif name == "interface_replaced":
            self.interface.delete()
            seed_mapping(make_interface(self.device, "eth10", iface_type="1000base-t"), "default", own=7910)
        elif name == "interface_gone":
            self.interface.delete()
        elif name == "interface_renamed":
            Interface.objects.filter(pk=self.interface.pk).update(name="eth9")
        elif name == "interface_unbound":
            seed_unmapped(self.interface)
        elif name == "vlan_removed":
            self.vlan.delete()
        elif name == "interface_mtu":
            Interface.objects.filter(pk=self.interface.pk).update(mtu=9100)
        elif name == "unrelated_vlan":
            VLAN.objects.create(vid=200, name="printers", status="active")
        else:
            raise AssertionError(name)

    def remove_target(self):
        self.change("interface_gone")

    def revoke(self, action):
        from users.models import ObjectPermission

        ObjectPermission.objects.filter(users=self.user, actions=[action], object_types__model="interface").delete()

    def other_subject(self):
        other = make_device(f"other-subject-{self.tag}")
        self.linked(other)
        return other

    def prepare_server(self, server_key):
        seed_mapping(self.device, server_key, own=42)
        seed_mapping(self.interface, server_key, own=7910)
        self.seed(server_key=server_key)

    def legacy_tokens(self):
        legacy = signing.dumps({"row": self.row}, salt="netbox_librenms_plugin.selection_evidence.interfaces")
        return [legacy, f"interface:{legacy}"]


class _LinkedRowScenario(_InterfaceRowScenario):
    """A device in a chassis whose other member holds the interface that the port links to; the sync renames its own."""

    # The name and the LibreNMS type of the port, and the type of its interface.
    port = ()
    # The name, the port ID and the type of the interface at the other end.
    end = ()

    def __init__(self, tag, client, settings, librenms_server):
        super().__init__(tag, client, settings, librenms_server)
        Interface.objects.filter(pk=self.interface.pk).update(name="old", type=self.port[2])

    def linked(self, device, server_key="default"):
        chassis, (_master, self.member) = make_virtual_chassis_members(f"contract-{self.tag}")
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=device)
        Device.objects.filter(pk=device.pk).update(virtual_chassis=chassis, vc_position=9)
        device.refresh_from_db()
        self.bind_end()
        return super().linked(device, server_key)

    def bind_end(self):
        name, port_id, iface_type = self.end
        self.target = bound_interface(self.member, name, port_id, iface_type=iface_type)

    def seed(self, subject=None, server_key="default", ports=None, **fields):
        name, if_type, _type = self.port
        super().seed(subject, server_key, [{**self.ports(name)[0], "ifType": if_type}, *self.end_ports()], **fields)

    def applied(self):
        return Interface.objects.get(pk=self.interface.pk).mtu == 1500


class _LAGMemberRowScenario(_LinkedRowScenario):
    """The port is a member of a LAG."""

    port = ("eth10", "ethernetCsmacd", "1000base-t")
    end = ("po1", 7930, "lag")
    relevant = {
        "name_taken": "effects.name.kind",
        "aggregate_replaced": "effects.lag.target",
        "aggregate_retyped": "effects.lag.promotes_as_is",
        "aggregate_no_longer_changeable": "effects.lag.promotion_refusal",
    }

    def end_ports(self):
        return [sync_port(7930, "po1", if_type="ieee8023adLag")]

    def seed(self, *args, **fields):
        super().seed(*args, port_stack=[port_pair(7910, 7930)], **fields)

    def change(self, name):
        if name == "name_taken":
            make_interface(self.device, "eth10")
        elif name == "aggregate_replaced":
            self.target.delete()
            self.bind_end()
        elif name == "aggregate_retyped":
            Interface.objects.filter(pk=self.target.pk).update(type="other")
        elif name == "aggregate_no_longer_changeable":
            self.revoke("change")
            grant(self.user, "change", Interface, constraints={"pk": self.interface.pk})
        else:
            raise AssertionError(name)


class _SubInterfaceRowScenario(_LinkedRowScenario):
    """The port is a sub-interface."""

    port = ("Ethernet9/1.10", "l2vlan", "virtual")
    end = ("Ethernet9/1", 7940, "1000base-t")
    relevant = {
        "parent_unbound": "effects.parent.is_namesake",
        "port_type_mapped": "effects.parent.promotes_as_synced",
    }

    def end_ports(self):
        return [sync_port(7940, "Ethernet9/1")]

    def change(self, name):
        if name == "parent_unbound":
            seed_unmapped(self.target)
        elif name == "port_type_mapped":
            InterfaceTypeMapping.objects.create(librenms_type="l2vlan", netbox_type="1000base-t")
        else:
            raise AssertionError(name)


LINKED_ROWS = (_LAGMemberRowScenario, _SubInterfaceRowScenario)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("scenario", "fact"), [(scenario, fact) for scenario in LINKED_ROWS for fact in (None, *scenario.relevant)]
)
def test_a_change_of_a_link_or_of_the_name_outcome_is_stale_with_its_path(
    client, settings, librenms_server, scenario, fact
):
    configure_librenms_servers(settings, SERVERS)
    row = scenario("linked-row", client, settings, librenms_server)
    token = row.mint()
    if fact is None:
        row.submit([token])
        assert row.applied()
        return
    row.change(fact)

    response = _assert_refused(row, [token])

    assert row.relevant[fact] in row.stale_paths(response)


def _leaves(kind, prefix=""):
    """Yield the path of every field below the dataclass *kind* that holds no dataclass itself."""
    for name, hint in typing.get_type_hints(kind).items():
        nested = [part for part in (hint, *typing.get_args(hint)) if dataclasses.is_dataclass(part)]
        if nested:
            yield from _leaves(nested[0], f"{prefix}{name}.")
        else:
            yield f"{prefix}{name}"


def test_every_signed_fact_of_an_interface_row_has_a_scenario():
    """A new field, at any depth, needs a scenario that changes its fact between the approval and the submit."""
    covered = {path for rows in (_InterfaceRowScenario, *LINKED_ROWS) for path in rows.relevant.values()}

    def of_any_link(path):
        """Return one path for the same field of the three links: only the port decides which link it is."""
        return re.sub(r"^effects\.(lag|parent|bridge)\.(?!port_id)", "effects.link.", path)

    signed = {of_any_link(path) for path in _leaves(InterfaceRowSync)}
    # The row key names the port, and one tab has one owner model.
    assert signed - set(map(of_any_link, covered)) == {"identity.port_id", "choices.model"}


SCENARIOS = {
    (intent.Resource.INTERFACE, "sync_row"): _InterfaceRowScenario,
    (intent.Resource.VLAN, "create"): _VLANCreateScenario,
    (intent.Resource.VLAN, "update"): _VLANUpdateScenario,
    (intent.Resource.MAPPING_LIFECYCLE, "link"): _LinkScenario,
    (intent.Resource.MAPPING_LIFECYCLE, "unlink"): _UnlinkScenario,
    (intent.Resource.MAPPING_LIFECYCLE, "relink"): _RelinkScenario,
    (intent.Resource.MAPPING_LIFECYCLE, "change_oob"): _ChangeOOBScenario,
    (intent.Resource.IP_ADDRESS, "sync_row"): _IPRowScenario,
}
ACTION_IDS = {key: f"{key[0]}.{key[1]}" for key in SCENARIOS}


def _actions():
    return pytest.mark.parametrize("key", list(SCENARIOS), ids=ACTION_IDS.get)


def _facts(kind):
    cases = [(key, name) for key, scenario in SCENARIOS.items() for name in getattr(scenario, kind)]
    return pytest.mark.parametrize(("key", "fact"), cases, ids=[f"{ACTION_IDS[key]}-{name}" for key, name in cases])


@pytest.fixture
def scenario_for(client, settings, librenms_server):
    configure_librenms_servers(settings, SERVERS)

    def build(key, tag=None):
        return SCENARIOS[key](tag or ACTION_IDS[key].replace(".", "-"), client, settings, librenms_server)

    return build


def _assert_refused(scenario, tokens, **submit):
    """Submit *tokens*, and assert that the request changed no domain table and applied nothing."""
    before = domain_state()
    response = scenario.submit(tokens, **submit)
    assert domain_state() == before
    assert not scenario.applied()
    return response


def _stale_paths(response, vid):
    return {
        path
        for text in message_texts(response)
        if (match := _STALE.match(text)) and f"VLAN {vid}" in match.group(1).split(", ")
        for path in match.group(2).split(", ")
    }


def _resign(token, change):
    prefix, _separator, signed = token.partition(":")
    envelope = signing.loads(signed, salt=f"{intent.SALT_NAMESPACE}:{prefix}")
    change(envelope)
    return f"{prefix}:{signing.dumps(envelope, salt=f'{intent.SALT_NAMESPACE}:{prefix}', compress=True)}"


def _foreign_resource(resource):
    return intent.Resource.IP_ADDRESS if resource is not intent.Resource.IP_ADDRESS else intent.Resource.VLAN


def test_every_registered_action_has_one_scenario():
    import netbox_librenms_plugin.assessment as assessment

    for module in pkgutil.walk_packages(assessment.__path__, prefix=f"{assessment.__name__}."):
        importlib.import_module(module.name)

    assert set(SCENARIOS) == intent.registered_actions()


@pytest.mark.django_db
class TestContract:
    @_actions()
    def test_an_unchanged_approval_applies(self, scenario_for, key):
        scenario = scenario_for(key)

        response = scenario.submit([scenario.mint()])

        assert response.status_code in (200, 302)
        assert scenario.applied()

    @_facts("relevant")
    def test_a_relevant_change_is_stale_with_its_path(self, scenario_for, key, fact):
        scenario = scenario_for(key)
        token = scenario.mint()
        scenario.change(fact)

        response = _assert_refused(scenario, [token])

        assert SCENARIOS[key].relevant[fact] in scenario.stale_paths(response)

    @_facts("unrelated")
    def test_an_unrelated_change_still_applies(self, scenario_for, key, fact):
        scenario = scenario_for(key)
        token = scenario.mint()
        scenario.change(fact)

        scenario.submit([token])

        assert scenario.applied()

    @_actions()
    def test_the_target_gone_is_stale(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()
        scenario.remove_target()

        response = _assert_refused(scenario, [token])

        assert scenario.target_gone_path in scenario.stale_paths(response)

    @_actions()
    def test_an_expired_approval_refuses(self, scenario_for, key, monkeypatch):
        scenario = scenario_for(key)
        with monkeypatch.context() as clock:
            clock.setattr(signing, "time", _Clock(time.time() - intent.MAX_AGE_SECONDS - 1))
            token = scenario.mint()

        _assert_refused(scenario, [token])

    @_actions()
    def test_a_tampered_token_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()

        _assert_refused(scenario, [token[:-1] + ("A" if token[-1] != "A" else "B")])

    @_actions()
    def test_a_cross_resource_token_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()
        prefix, _separator, signed = token.partition(":")
        other = _foreign_resource(scenario.resource).value
        envelope = signing.loads(signed, salt=f"{intent.SALT_NAMESPACE}:{prefix}")
        foreign = signing.dumps(envelope, salt=f"{intent.SALT_NAMESPACE}:{other}", compress=True)

        _assert_refused(scenario, [f"{other}:{signed}"])
        _assert_refused(scenario, [f"{other}:{foreign}"])
        _assert_refused(scenario, [f"{prefix}:{foreign}"])

    @_actions()
    def test_another_actor_refuses(self, scenario_for, key, client):
        scenario = scenario_for(key)
        token = scenario.mint()
        client.force_login(make_user_with_perms(f"other-actor-{scenario.tag}", scenario.permissions))

        _assert_refused(scenario, [token])

    @_actions()
    def test_another_subject_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()
        other = scenario.other_subject()

        _assert_refused(scenario, [token], subject=other)

    @_actions()
    def test_another_server_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()
        scenario.prepare_server("other")

        _assert_refused(scenario, [token], server_key="other")

    @_actions()
    def test_another_action_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()
        others = sorted({action for _resource, action in SCENARIOS} - {key[1]}) + ["delete", "convert"]

        for other in others:
            _assert_refused(scenario, [_resign(token, lambda envelope, other=other: envelope.update(action=other))])

    @_actions()
    def test_a_missing_token_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        scenario.mint()

        _assert_refused(scenario, [])
        _assert_refused(scenario, [""])

    @_actions()
    def test_a_duplicate_token_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()

        _assert_refused(scenario, [token, token])

    @_actions()
    def test_a_legacy_token_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        scenario.mint()

        for legacy in scenario.legacy_tokens():
            _assert_refused(scenario, [legacy])

    @_actions()
    def test_a_revoked_permission_refuses(self, scenario_for, key):
        scenario = scenario_for(key)
        token = scenario.mint()
        scenario.revoke(scenario.revoked)

        response = _assert_refused(scenario, [token])

        assert any("Missing permissions" in text for text in message_texts(response))


@pytest.mark.django_db
def test_an_unconfirmed_rename_discloses_its_token_and_the_disclosed_token_applies(scenario_for):
    scenario = scenario_for((intent.Resource.VLAN, "update"), tag="disclosure")
    token = scenario.mint()
    before = domain_state()

    disclosure = sync(scenario.client, scenario.device, [token])

    assert domain_state() == before
    assert [conflict["token"] for conflict in disclosure.context["conflicts"]] == [token]
    assert scenario.submit([token]).status_code == 200
    assert scenario.applied()


@pytest.mark.django_db
def test_a_token_carries_only_what_the_viewer_may_see(client, settings):
    """A signed payload is readable, so a VLAN outside the viewer's scope never enters it, nor a message."""
    from netbox_librenms_plugin.tests.view_test_helpers import grant

    configure_librenms_servers(settings, SERVERS)
    device = seed_mapping(make_device("contract-disclosure"), "default", own=42)
    hidden_group = VLANGroup.objects.create(name="contract-hidden", slug="contract-hidden")
    hidden = VLAN.objects.create(vid=100, group=hidden_group, name="secret-name", status="active")
    user = make_user_with_perms(
        "contract-disclosure", [("view", Device), ("view", VLANGroup), ("add", VLAN), ("change", VLAN)]
    )
    user = grant(user, "view", VLAN, constraints={"group__name": "another-group"})
    seed_vlans(device, [{"vlan_vlan": 100, "vlan_name": "users"}])
    client.force_login(user)

    tokens = [
        tab_tokens(client, device)[100],
        chosen_token(client, device, 100, hidden_group),
    ]

    for token in tokens:
        payload = signing.loads(token.partition(":")[2], salt=f"{intent.SALT_NAMESPACE}:vlan")
        assert payload["operation"]["assumptions"] == {"target": None}
        assert "secret-name" not in str(payload) and f"'vlan': {hidden.pk}" not in str(payload)
    response = _assert_refused(_SingleTokenRoute(client, device), [tokens[1]])
    assert "assumptions.target" in _stale_paths(response, 100)
    assert not any("secret-name" in text for text in message_texts(response))


class _SingleTokenRoute:
    """Submit tokens to one device's VLAN route; nothing a refused submit could apply is in scope."""

    def __init__(self, client, device):
        self.client, self.device = client, device

    def submit(self, tokens):
        return sync(self.client, self.device, tokens)

    def applied(self):
        return VLAN.objects.filter(vid=100, name="users").exists()


@pytest.mark.django_db
def test_a_repeated_token_cannot_clear_the_way_for_another_token_of_its_vid(client, settings):
    """[T1, T1, T2] for one VID refuses both choices; an unrelated VID still applies."""
    configure_librenms_servers(settings, SERVERS)
    device = seed_mapping(make_device("contract-repeat"), "default", own=42)
    first = VLANGroup.objects.create(name="contract-repeat-a", slug="contract-repeat-a")
    second = VLANGroup.objects.create(name="contract-repeat-b", slug="contract-repeat-b")
    seed_vlans(device, [{"vlan_vlan": 100, "vlan_name": "users"}, {"vlan_vlan": 200, "vlan_name": "printers"}])
    client.force_login(make_user_with_perms("contract-repeat", VLAN_PERMISSIONS))
    in_first = chosen_token(client, device, 100, first)
    in_second = chosen_token(client, device, 100, second)

    response = sync(client, device, [in_first, in_first, in_second, tab_tokens(client, device)[200]])

    assert not VLAN.objects.filter(vid=100).exists()
    assert VLAN.objects.filter(vid=200, name="printers").exists()
    assert "identity.duplicate" in _stale_paths(response, 100)


class _DependentRename:
    """VID 100 is named users in a group; the source renames it to staff and creates VID 200 named users."""

    def __init__(self, client, settings, tag, permissions=VLAN_PERMISSIONS):
        configure_librenms_servers(settings, SERVERS)
        self.client = client
        self.device = seed_mapping(make_device(f"dependent-{tag}"), "default", own=42)
        self.group = VLANGroup.objects.create(name=f"dependent-{tag}", slug=f"dependent-{tag}")
        self.vlan = VLAN.objects.create(vid=100, group=self.group, name="users", status="active")
        self.seed("users")
        self.user = make_user_with_perms(f"dependent-{tag}", permissions)
        client.force_login(self.user)
        self.rename = tab_tokens(client, self.device)[100]
        self.create = chosen_token(client, self.device, 200, self.group)

    def seed(self, name_of_200):
        seed_vlans(
            self.device, [{"vlan_vlan": 100, "vlan_name": "staff"}, {"vlan_vlan": 200, "vlan_name": name_of_200}]
        )

    def names(self):
        return dict(VLAN.objects.filter(group=self.group).values_list("vid", "name"))


@pytest.mark.django_db
class TestDependentVLANOperations:
    """A create that takes the name a rename frees depends on it: they verify and write as one group."""

    def test_a_stale_dependent_member_writes_nothing_of_its_group(self, client, settings):
        case = _DependentRename(client, settings, "stale")
        case.seed("guests")
        before = domain_state()

        response = sync(client, case.device, [case.rename, case.create], confirm=True)

        assert domain_state() == before
        assert case.names() == {100: "users"}
        assert "effects.name" in _stale_paths(response, 100)
        assert "effects.name" in _stale_paths(response, 200)

    def test_an_unchanged_group_writes_every_member_in_the_writer_schedule(self, client, settings):
        case = _DependentRename(client, settings, "control")

        # The create comes first in the request; the writer still renames first, which frees the name.
        sync(client, case.device, [case.create, case.rename], confirm=True)

        assert case.names() == {100: "staff", 200: "users"}

    def test_a_write_failure_in_the_group_rolls_back_every_member(self, client, settings):
        from netbox_librenms_plugin.tests.view_test_helpers import grant

        permissions = [permission for permission in VLAN_PERMISSIONS if permission != ("add", VLAN)]
        case = _DependentRename(client, settings, "rollback", permissions)
        # The new VLAN falls outside the add constraint, so the create fails after the rename wrote.
        client.force_login(grant(case.user, "add", VLAN, constraints={"vid": 999}))

        response = sync(client, case.device, [case.rename, case.create], confirm=True)

        assert case.names() == {100: "users"}
        texts = message_texts(response)
        assert any(text.startswith("VLAN 200: ") and "add permission" in text for text in texts)
        assert any(text.startswith("VLAN 100: ") and "group failed" in text for text in texts)

    def test_a_rolled_back_group_discards_only_its_queued_events(self, client, settings):
        from uuid import uuid4

        from netbox.context import current_request, events_queue

        from netbox_librenms_plugin.tests.view_test_helpers import grant, make_request, post
        from netbox_librenms_plugin.views.sync.vlans import SyncVLANsView

        permissions = [permission for permission in VLAN_PERMISSIONS if permission != ("add", VLAN)]
        case = _DependentRename(client, settings, "rollback-events", permissions)
        user = grant(case.user, "add", VLAN, constraints={"vid": 999})
        request = make_request(
            "post",
            {
                "server_key": "default",
                "action": "create_vlans",
                intent.FIELD: [case.rename, case.create],
                "confirm_conflicts": "1",
            },
            user=user,
        )
        request.id = uuid4()
        request_token = current_request.set(request)
        queue_token = events_queue.set({})
        try:
            earlier = VLAN.objects.create(vid=400, name="earlier-success", status="active")
            assert events_queue.get()

            response = post(SyncVLANsView(), request, object_type="device", object_id=case.device.pk)

            assert response.status_code == 302
            assert case.names() == {100: "users"}
            assert [event["object_id"] for event in events_queue.get().values()] == [earlier.pk]
        finally:
            events_queue.reset(queue_token)
            current_request.reset(request_token)

    def test_a_rolled_back_group_sends_no_event(self, client, settings, flushed_events):
        """The rename wrote and the create was refused; both roll back, so neither save's event is sent."""
        from netbox_librenms_plugin.tests.view_test_helpers import grant

        permissions = [permission for permission in VLAN_PERMISSIONS if permission != ("add", VLAN)]
        case = _DependentRename(client, settings, "rollback-events", permissions)
        client.force_login(grant(case.user, "add", VLAN, constraints={"vid": 999}))

        sync(client, case.device, [case.rename, case.create], confirm=True)

        assert case.names() == {100: "users"}
        assert flushed_events == []

    def test_an_unconfirmed_group_is_disclosed_whole_and_its_tokens_apply_it(self, client, settings):
        case = _DependentRename(client, settings, "disclosure")
        before = domain_state()

        disclosure = sync(client, case.device, [case.create, case.rename])

        assert domain_state() == before
        assert sorted(conflict["token"] for conflict in disclosure.context["conflicts"]) == sorted(
            [case.create, case.rename]
        )
        sync(client, case.device, [conflict["token"] for conflict in disclosure.context["conflicts"]], confirm=True)
        assert case.names() == {100: "staff", 200: "users"}

    def test_unrelated_operations_still_succeed_partially(self, client, settings):
        case = _DependentRename(client, settings, "partial")
        seed_vlans(case.device, [{"vlan_vlan": 300, "vlan_name": "printers"}, {"vlan_vlan": 301, "vlan_name": "voice"}])
        tokens = tab_tokens(client, case.device)
        seed_vlans(case.device, [{"vlan_vlan": 300, "vlan_name": "changed"}, {"vlan_vlan": 301, "vlan_name": "voice"}])

        response = sync(client, case.device, [tokens[300], tokens[301]])

        assert not VLAN.objects.filter(vid=300).exists()
        assert VLAN.objects.filter(vid=301, name="voice").exists()
        assert "effects.name" in _stale_paths(response, 300)


class _RenameChain:
    """VID 100 and VID 200 hold alpha and beta in one group; the source proposes the names *proposed*."""

    def __init__(self, client, settings, tag, proposed):
        configure_librenms_servers(settings, SERVERS)
        self.device = seed_mapping(make_device(f"chain-{tag}"), "default", own=42)
        self.group = VLANGroup.objects.create(name=f"chain-{tag}", slug=f"chain-{tag}")
        VLAN.objects.create(vid=100, group=self.group, name="alpha", status="active")
        VLAN.objects.create(vid=200, group=self.group, name="beta", status="active")
        seed_vlans(
            self.device, [{"vlan_vlan": 100, "vlan_name": proposed[0]}, {"vlan_vlan": 200, "vlan_name": proposed[1]}]
        )
        client.force_login(make_user_with_perms(f"chain-{tag}", VLAN_PERMISSIONS))
        self.tokens = tab_tokens(client, self.device)

    def names(self):
        return dict(VLAN.objects.filter(group=self.group).values_list("vid", "name"))


@pytest.mark.django_db
class TestRenameSchedule:
    """The writer frees a name before another member of the group takes it, whatever the request order."""

    @pytest.mark.parametrize("order", [(100, 200), (200, 100)], ids=["vid-order", "reverse-order"])
    def test_a_rename_chain_applies_in_either_submission_order(self, client, settings, order):
        case = _RenameChain(client, settings, f"order-{order[0]}", ("beta", "gamma"))

        sync(client, case.device, [case.tokens[vid] for vid in order], confirm=True)

        assert case.names() == {100: "beta", 200: "gamma"}

    def test_a_name_swap_refuses_its_group_and_writes_nothing(self, client, settings):
        case = _RenameChain(client, settings, "swap", ("beta", "alpha"))
        before = domain_state()

        response = sync(client, case.device, [case.tokens[100], case.tokens[200]], confirm=True)

        assert domain_state() == before
        assert "schedule.cycle" in _stale_paths(response, 100)
        assert "schedule.cycle" in _stale_paths(response, 200)
