"""
Unlink, relink and change_oob through the real routes, with the interface cascade.

The unlink confirmation or the mapping editor offers each token, the lifecycle route applies it, and
each test reads the real database. The scope is a Device, every member of a virtual chassis, or a VM.
"""

import html
import re

import pytest
from dcim.models import Device, Interface, VirtualChassis
from django.core import signing
from django.db import connection
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin.mapping_owner import MISPLACED_MESSAGE, NO_MASTER_MESSAGE, NOT_OWNER_MESSAGE
from netbox_librenms_plugin.models import LibreNMSSettings
from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    ip_on,
    make_cluster,
    make_device,
    make_interface,
    make_virtual_chassis_members,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.link_intent_helpers import (
    edit_mapping,
    give_primary_ip,
    lifecycle_url,
    message_texts,
    offered_token,
    page_link,
    register_match,
    stale_paths,
    sync_page,
    unlink_page,
)
from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_when_waited, second_connection
from netbox_librenms_plugin.tests.mapping_fixtures import (
    mapped_on_server_constraint,
    mapping_summary,
    seed_legacy,
    seed_malformed_entry,
    seed_mapping,
    seed_mapping_row,
    seed_quarantined,
)
from netbox_librenms_plugin.tests.view_test_helpers import domain_state, grant, make_user_with_perms
from netbox_librenms_plugin.views.sync.mapping_lifecycle import sync_page_url

PERMISSIONS = [
    (action, model) for model in (Device, VirtualMachine, Interface, VMInterface) for action in ("view", "change")
]
SCOPES = pytest.mark.parametrize("kind", ["device", "chassis", "vm"])


@pytest.fixture
def server(settings, librenms_server):
    configure_librenms_servers(
        settings,
        {
            key: {"display_name": f"{key.title()} LibreNMS", "librenms_url": librenms_server.url, "api_token": "t"}
            for key in ("default", "other")
        },
    )
    # The IDs that the tests type into the editor.
    for device_id in (4110, 4111, 4199, 4799):
        librenms_server.register_device_row(device_id, device_id)
    return librenms_server


@pytest.fixture
def writer(client):
    client.force_login(make_user_with_perms("unlink-writer", PERMISSIONS))
    return client


def _scope(kind, tag):
    """Return the object that holds the mapping, and the objects whose interfaces are its scope."""
    if kind == "device":
        device = make_device(tag)
        return device, [device]
    if kind == "chassis":
        _chassis, members = make_virtual_chassis_members(tag)
        return members[0], members
    vm = make_vm(tag, make_cluster(f"{tag}-cluster"))
    return vm, [vm]


def _interface(parent, name, **ports):
    """Create an interface on *parent* with the port ID of each server in *ports*."""
    if isinstance(parent, VirtualMachine):
        interface = VMInterface.objects.create(virtual_machine=parent, name=name)
    else:
        interface = make_interface(parent, name)
    for server_key, port_id in ports.items():
        seed_mapping(interface, server_key, own=port_id)
    return interface


def _linked(kind, tag):
    """Return a linked object with ports on two servers in its scope, and its interfaces by name."""
    owner, parents = _scope(kind, tag)
    seed_mapping(owner, "default", own=4100, save=False)
    seed_mapping(owner, "default", oob=4101, oob_type="idrac", save=False)
    seed_mapping(owner, "other", own=4102, save=False)
    seed_mapping(owner, "default", preferred=True)
    interfaces = {
        "both": _interface(parents[0], "eth0", default=5100, other=5200),
        "default": _interface(parents[-1], "eth1", default=5101),
        "none": _interface(parents[0], "eth2"),
    }
    return owner, interfaces


def _fresh(obj):
    return type(obj).objects.get(pk=obj.pk)


def _change_records(obj):
    from core.models import ObjectChange
    from django.contrib.contenttypes.models import ContentType

    return ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(type(obj)), changed_object_id=obj.pk
    ).count()


def _confirm(client, obj, token, server_key="default"):
    return client.post(lifecycle_url(obj), {"server_key": server_key, intent.FIELD: [token]})


def _ports(interfaces):
    return {name: mapping_summary(_fresh(interface)) for name, interface in interfaces.items()}


def _signed_operation(token):
    return signing.loads(token.partition(":")[2], salt=f"{intent.SALT_NAMESPACE}:mapping_lifecycle")["operation"]


@pytest.mark.django_db
@SCOPES
class TestHostChanges:
    """Each change writes the object and its scope's interfaces together; other servers' entries stay."""

    def test_unlink_removes_the_entry_its_preference_and_the_scope_ports(self, writer, server, kind):
        owner, interfaces = _linked(kind, f"unlink-{kind}")
        records = {name: _change_records(interface) for name, interface in interfaces.items()}
        owner_records = _change_records(owner)

        response = _confirm(writer, owner, offered_token(unlink_page(writer, owner)))

        assert response.status_code == 302
        assert mapping_summary(_fresh(owner)) == {"other": {"own": 4102}}
        assert _ports(interfaces) == {"both": {"other": {"own": 5200}}, "default": {}, "none": {}}
        assert _change_records(owner) == owner_records + 1
        assert {name: _change_records(interface) - records[name] for name, interface in interfaces.items()} == {
            "both": 1,
            "default": 1,
            "none": 0,
        }

    def test_relink_replaces_the_own_id_and_clears_the_scope_ports(self, writer, server, kind):
        owner, interfaces = _linked(kind, f"relink-{kind}")
        # A port binding on the same server outside the scope, on an object of the same kind, stays as it is.
        _other, other_parents = _scope(kind, f"relink-{kind}-bystander")
        bystander = _interface(other_parents[-1], "eth9", default=5300)

        confirmation = edit_mapping(writer, owner, own_id="4110")
        assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
        _confirm(writer, owner, offered_token(confirmation))

        assert mapping_summary(_fresh(owner)) == {
            "default": {"own": 4110, "oob": 4101, "oob_type": "idrac"},
            "other": {"own": 4102},
            "preferred": "default",
        }
        assert _ports(interfaces) == {"both": {"other": {"own": 5200}}, "default": {}, "none": {}}
        assert mapping_summary(_fresh(bystander)) == {"default": {"own": 5300}}

    @pytest.mark.parametrize(
        ("typed", "expected"),
        [
            ({"oob_id": "4111", "oob_type": "ilo"}, {"own": 4100, "oob": 4111, "oob_type": "ilo"}),
            ({"oob_id": "", "oob_type": ""}, {"own": 4100}),
        ],
        ids=["replace", "clear"],
    )
    def test_change_oob_replaces_or_clears_the_oob_and_clears_the_scope_ports(
        self, writer, server, kind, typed, expected
    ):
        owner, interfaces = _linked(kind, f"oob-{kind}-{typed['oob_id'] or 'clear'}")

        _confirm(writer, owner, offered_token(edit_mapping(writer, owner, **typed)))

        assert mapping_summary(_fresh(owner)) == {"default": expected, "other": {"own": 4102}, "preferred": "default"}
        assert _ports(interfaces) == {"both": {"other": {"own": 5200}}, "default": {}, "none": {}}

    def test_a_writer_who_may_change_but_not_view_the_scope_confirms_and_applies_the_change(self, client, server, kind):
        owner, interfaces = _linked(kind, f"change-only-{kind}")
        client.force_login(make_user_with_perms(f"change-only-{kind}", [p for p in PERMISSIONS if p[0] == "change"]))

        response = _confirm(client, owner, offered_token(edit_mapping(client, owner, own_id="4110")))

        assert mapping_summary(_fresh(owner))["default"] == {"own": 4110, "oob": 4101, "oob_type": "idrac"}
        assert response.url == sync_page_url(owner, server_key="default")
        assert _ports(interfaces) == {"both": {"other": {"own": 5200}}, "default": {}, "none": {}}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("other_entry", "clears", "after"),
    [(False, True, {}), (True, False, {"other": {"own": 4701}, "preferred": "other"})],
    ids=["last-entry", "other-entry-stays"],
)
def test_unlink_keeps_a_preference_for_another_server_only_while_an_entry_stays(
    writer, server, other_entry, clears, after
):
    """A container with no server entry left is removed, so the signed effect names its preference too."""
    owner = seed_mapping(make_device(f"unlink-preference-{other_entry}"), "default", own=4700)
    if other_entry:
        seed_mapping(owner, "other", own=4701)
    seed_mapping(owner, "other", preferred=True)
    token = offered_token(unlink_page(writer, owner))

    _confirm(writer, owner, token)

    assert _signed_operation(token)["effects"]["clears_preference"] is clears
    assert mapping_summary(_fresh(owner)) == after


@pytest.mark.django_db
class TestTheConfirmationNamesItsEffects:
    def test_the_unlink_page_lists_each_cleared_interface_and_writes_nothing(self, writer, server):
        owner, _interfaces = _linked("chassis", "unlink-page")
        before = domain_state()

        response = unlink_page(writer, owner)

        assert domain_state() == before
        listed = {(row["parent"], row["name"]) for row in response.context["interfaces"]}
        members = list(Device.objects.filter(virtual_chassis=owner.virtual_chassis).order_by("pk"))
        assert listed == {(members[0].name, "eth0"), (members[1].name, "eth1")}
        assert (response.context["before"].own_id, response.context["before"].oob_id) == (4100, 4101)

    def test_an_unconfigured_server_unlinks_too(self, writer, server):
        owner = seed_mapping(make_device("unlink-retired"), "retired", own=4200)
        seed_mapping(owner, "default", own=4201)
        interface = _interface(owner, "eth0", retired=5300, default=5301)

        _confirm(writer, owner, offered_token(unlink_page(writer, owner, "retired")), "retired")

        assert mapping_summary(_fresh(owner)) == {"default": {"own": 4201}}
        assert mapping_summary(_fresh(interface)) == {"default": {"own": 5301}}

    def test_the_sync_page_offers_unlink_for_each_mapped_server(self, writer, server):
        owner = seed_mapping(make_device("unlink-actions"), "retired", own=4210)
        seed_mapping(owner, "default", own=4211)

        body = sync_page(writer, owner).content.decode()

        assert 'data-unlink-server="default"' in body
        assert 'data-unlink-server="retired"' in body

    @pytest.mark.parametrize("entry", ["editor", "unlink"])
    def test_cancel_and_refusal_return_to_the_server_that_the_page_showed(self, writer, server, entry):
        """The page shows the default server; the change is on the other server."""
        owner, interfaces = _linked("device", f"return-{entry}")

        def confirmation():
            if entry == "editor":
                return edit_mapping(writer, owner, "other", own_id="4199", active_server_key="default")
            # The Unlink action that the sync page of the default server renders for the other server.
            body = sync_page(writer, owner, server_key="default").content.decode()
            [href] = re.findall(r'href="([^"]*action=unlink[^"]*)"[^>]*data-unlink-server="other"', body)
            return writer.get(html.unescape(href))

        cancel_url = confirmation().context["cancel_url"]
        seed_legacy(interfaces["none"], 79)
        refused = confirmation()

        assert cancel_url == sync_page_url(owner, server_key="default")
        assert refused.status_code == 302
        assert refused.url == sync_page_url(owner, server_key="default")

    def test_the_cancel_of_an_unlink_returns_to_the_tab_of_a_later_tab_switch(self, writer, server):
        """The Connections card stays outside the swapped tab region, so its Unlink action names no tab."""
        owner, _interfaces = _linked("device", "unlink-tab-switch")
        body = sync_page(writer, owner, server_key="default", tab="interfaces").content.decode()
        # The htmx tab switch requests the same page with the new tab.
        sync_page(writer, owner, server_key="default", tab="cables")
        [href] = re.findall(r'href="([^"]*action=unlink[^"]*)"[^>]*data-unlink-server="other"', body)

        cancel_url = writer.get(html.unescape(href)).context["cancel_url"]

        assert writer.get(cancel_url).context["active_sync_tab"] == "cables"

    def test_a_viewer_without_change_permission_gets_no_unlink(self, client, server):
        owner = seed_mapping(make_device("unlink-viewer"), "default", own=4220)
        client.force_login(make_user_with_perms("unlink-viewer", [("view", Device)]))
        before = domain_state()

        body = sync_page(client, owner).content.decode()
        response = unlink_page(client, owner)

        assert "data-unlink-server" not in body
        assert response.status_code == 302
        assert message_texts(response) == ["Missing permissions: dcim.change_device"]
        assert domain_state() == before


@pytest.mark.django_db
class TestStale:
    """A change of the object entry, the membership or the cascade after the offer is stale and writes nothing."""

    @pytest.mark.parametrize(
        ("fact", "path"),
        [
            ("interface_added", "effects.interfaces.count"),
            ("interface_removed", "effects.interfaces.count"),
            ("port_changed", "effects.interfaces.digest"),
            ("entry_changed", "assumptions.entry.own_id"),
            ("member_joined", "assumptions.membership.count"),
            ("member_left", "assumptions.membership.count"),
            ("legacy_interface", "assumptions.refused_interfaces"),
            ("migration_marker", "assumptions.migrated"),
        ],
    )
    def test_a_relevant_change_is_stale(self, writer, server, fact, path):
        owner, interfaces = _linked("chassis", f"stale-{fact}")
        second = Device.objects.filter(virtual_chassis=owner.virtual_chassis).exclude(pk=owner.pk).get()
        token = offered_token(unlink_page(writer, owner))
        if fact == "interface_added":
            _interface(second, "eth9", default=5109)
        elif fact == "interface_removed":
            interfaces["default"].delete()
        elif fact == "port_changed":
            seed_mapping(_fresh(interfaces["default"]), "default", own=5199)
        elif fact == "entry_changed":
            seed_mapping(_fresh(owner), "default", own=4199)
        elif fact == "member_joined":
            joined = make_device("stale-joined")
            joined.virtual_chassis, joined.vc_position = owner.virtual_chassis, 3
            joined.save()
        elif fact == "member_left":
            Device.objects.filter(pk=second.pk).update(virtual_chassis=None, vc_position=None)
        elif fact == "legacy_interface":
            seed_legacy(interfaces["none"], 77)
        else:
            seed_mapping(_fresh(owner), "default", migrated_to=make_device("stale-winner").pk)
        before = domain_state()

        response = _confirm(writer, owner, token)

        assert domain_state() == before
        assert path in stale_paths(response, owner.name)

    def test_an_unrelated_change_still_applies(self, writer, server):
        owner, interfaces = _linked("chassis", "stale-unrelated")
        token = offered_token(unlink_page(writer, owner))
        seed_mapping(_fresh(interfaces["both"]), "other", own=5299)
        Device.objects.filter(pk=owner.pk).update(description="changed")

        _confirm(writer, owner, token)

        assert mapping_summary(_fresh(owner)) == {"other": {"own": 4102}}
        assert mapping_summary(_fresh(interfaces["both"])) == {"other": {"own": 5299}}

    @pytest.mark.parametrize("kind", ["device", "vm"])
    def test_custom_fields_that_became_unreadable_after_the_offer_are_stale(self, writer, server, kind):
        owner, _interfaces = _linked(kind, f"stale-unreadable-{kind}")
        token = offered_token(edit_mapping(writer, owner, own_id="4110"))
        type(owner).objects.filter(pk=owner.pk).update(custom_field_data=[])
        before = domain_state()

        response = _confirm(writer, owner, token)

        assert domain_state() == before
        assert "assumptions.linkable" in stale_paths(response, owner.name)

    def test_clearing_ids_that_another_writer_replaced_is_refused(self, writer, server):
        """The operator cleared the IDs that the form showed, not the ones that are stored now."""
        owner, _interfaces = _linked("device", "stale-cleared-form")
        shown = {"shown_own_id": "4100", "shown_oob_id": "4101", "shown_oob_type": "idrac"}
        seed_mapping(_fresh(owner), "default", own=4199)
        before = domain_state()

        response = edit_mapping(writer, owner, own_id="", oob_id="", oob_type="", **shown)

        assert response.status_code == 302
        assert len(message_texts(response)) == 1
        assert domain_state() == before

    @pytest.mark.parametrize("kind", ["device", "vm"])
    def test_an_unlink_of_custom_fields_that_became_unreadable_is_refused(self, writer, server, kind):
        owner, _interfaces = _linked(kind, f"unlink-unreadable-{kind}")
        type(owner).objects.filter(pk=owner.pk).update(custom_field_data=[])
        before = domain_state()

        response = unlink_page(writer, owner)

        assert response.status_code == 302
        assert len(message_texts(response)) == 1
        assert domain_state() == before

    def test_a_server_removed_after_the_offer_is_stale(self, writer, server, settings):
        """The editor changes only a configured server, and its confirmation follows the same rule."""
        owner, _interfaces = _linked("device", "stale-server-removed")
        token = offered_token(edit_mapping(writer, owner, own_id="4110"))
        configure_librenms_servers(
            settings, {"other": {"display_name": "Other LibreNMS", "librenms_url": server.url, "api_token": "t"}}
        )
        before = domain_state()

        response = _confirm(writer, owner, token)

        assert domain_state() == before
        assert "server.configured" in stale_paths(response, owner.name)

    @pytest.mark.parametrize(
        ("typed", "fact"),
        [({"own_id": "4110"}, "own_oob_ip"), ({"oob_id": "4111", "oob_type": "ilo"}, "foreign_oob_ip")],
        ids=["relink", "change-oob"],
    )
    def test_a_new_id_that_the_identity_rule_refuses_after_the_offer_is_stale(self, writer, server, typed, fact):
        """The signed facts of the LibreNMS device decide again: its address became the OOB IP of a Device."""
        owner, _interfaces = _linked("device", f"stale-identity-{fact}")
        token = offered_token(edit_mapping(writer, owner, **typed))
        holder = owner if fact == "own_oob_ip" else make_device("stale-identity-holder")
        holder = _fresh(holder)
        holder.oob_ip = ip_on(holder, "192.0.2.200/32", "mgmt-oob")
        holder.save()
        before = domain_state()

        response = _confirm(writer, owner, token)

        assert domain_state() == before
        assert "assumptions.refusal" in stale_paths(response, owner.name)

    def test_a_malformed_change_of_the_object_entry_is_stale(self, writer, server):
        """The decoded IDs stay the same, so only the digest of the exact stored entry sees the change."""
        owner = seed_mapping(make_device("stale-entry-malformed"), "default", own=4120)
        _interface(owner, "eth0", default=5120)
        token = offered_token(unlink_page(writer, owner))
        seed_malformed_entry(_fresh(owner), "default", {"id": 4120, "oob": {"id": "abc"}})
        before = domain_state()

        response = _confirm(writer, owner, token)

        assert domain_state() == before
        assert "assumptions.entry.digest" in stale_paths(response, owner.name)

    def test_a_stale_change_names_the_object_to_a_writer_who_may_only_change_it(self, client, server):
        owner, _interfaces = _linked("chassis", "stale-change-only")
        client.force_login(make_user_with_perms("stale-change-only", [p for p in PERMISSIONS if p[0] == "change"]))
        token = offered_token(edit_mapping(client, owner, own_id="4110"))
        seed_mapping(_fresh(owner), "default", own=4199)

        response = _confirm(client, owner, token)

        assert "assumptions.entry.own_id" in stale_paths(response, owner.name)


@pytest.mark.django_db
class TestRefusals:
    @pytest.mark.parametrize("value", ["legacy", "invalid"])
    def test_a_legacy_or_invalid_interface_value_in_the_scope_refuses_and_names_it(self, writer, server, value):
        owner, interfaces = _linked("chassis", f"refuse-interface-{value}")
        if value == "legacy":
            seed_legacy(interfaces["none"], 78)
        else:
            seed_quarantined(interfaces["none"])
        before = domain_state()

        response = unlink_page(writer, owner)

        assert response.status_code == 302
        assert domain_state() == before
        [text] = message_texts(response)
        assert f"{owner.name} eth2" in text

    @pytest.mark.parametrize(
        ("entry", "tag"),
        [
            (True, "bool"),
            ("not-a-port", "text"),
            ({"id": 0}, "zero-id"),
            ({"id": 5110, "oob": {"id": "abc"}}, "port-with-unreadable-oob"),
            ({"id": 5110, "oob": {"id": 5111, "type": "ilo"}}, "port-with-oob"),
            ({"id": 5110, "note": "hand edit"}, "port-with-unknown-key"),
            (None, "no-json-object"),
            (
                {"id": 5110, "_migrated_to": {"device_id": 1, "server_key": "default", "at": "2026-11-01T00:00:00Z"}},
                "port-with-marker",
            ),
        ],
        ids=[
            "bool",
            "text",
            "zero-id",
            "port-with-unreadable-oob",
            "port-with-oob",
            "port-with-unknown-key",
            "no-json-object",
            "port-with-marker",
        ],
    )
    def test_a_malformed_interface_entry_in_the_scope_refuses_and_names_it(
        self, writer, server, flushed_events, entry, tag
    ):
        owner, interfaces = _linked("device", f"refuse-entry-{tag}")
        if tag == "no-json-object":
            Interface.objects.filter(pk=interfaces["none"].pk).update(custom_field_data=[])
        else:
            seed_malformed_entry(interfaces["none"], "default", entry)
        before = domain_state()

        response = unlink_page(writer, owner)

        assert response.status_code == 302
        assert domain_state() == before
        assert flushed_events == []
        [text] = message_texts(response)
        assert f"{owner.name} eth2" in text

    @pytest.mark.parametrize(
        ("action", "entry", "typed"),
        [
            ("unlink", {"id": 4120, "oob": {"id": "abc"}}, None),
            ("relink", {"id": 4120, "oob": {"id": "abc"}}, {"own_id": "4121"}),
            ("change_oob", {"id": "abc", "oob": {"id": 4130, "type": "ilo"}}, {"oob_id": "4131"}),
        ],
    )
    def test_a_malformed_object_entry_refuses_before_any_offer(self, writer, server, action, entry, typed):
        """The decoder drops the unreadable ID, so the change would remove a value that the page never showed."""
        owner = seed_malformed_entry(make_device(f"refuse-object-entry-{action}"), "default", entry)
        _interface(owner, "eth0", default=5130)
        before = domain_state()

        response = unlink_page(writer, owner) if typed is None else edit_mapping(writer, owner, **typed)

        assert response.status_code == 302
        assert domain_state() == before
        assert len(message_texts(response)) == 1

    @pytest.mark.parametrize("stored", ["unmapped", "migrated"])
    @pytest.mark.parametrize("changeable", [True, False], ids=["change-only", "hidden"])
    def test_an_early_refusal_names_the_subject_only_to_an_actor_who_may_see_it(
        self, client, server, stored, changeable
    ):
        """A change grant lets the actor see the subject ("may see" is view or change), so the refusal names it."""
        tag = f"refuse-unviewed-{stored}-{changeable}"
        owner = make_device(tag)
        if stored == "migrated":
            seed_mapping(owner, "default", migrated_to=make_device(f"{tag}-winner").pk)
        granted = owner if changeable else make_device(f"{tag}-other")
        client.force_login(
            make_user_with_perms(f"actor-{stored}-{changeable}", [("change", Device)], constraints={"pk": granted.pk})
        )
        before = domain_state()

        response = unlink_page(client, owner)

        assert domain_state() == before
        texts = message_texts(response)
        assert (response.status_code, len(texts)) == ((302, 1) if changeable else (404, 0))
        assert any(owner.name in text for text in texts) is changeable
        assert owner.name not in response.content.decode()

    def test_a_refused_interface_is_named_to_a_writer_who_may_only_change_it(self, client, server):
        owner, interfaces = _linked("chassis", "refuse-change-only")
        seed_legacy(interfaces["none"], 80)
        client.force_login(make_user_with_perms("refuse-change-only", [p for p in PERMISSIONS if p[0] == "change"]))

        [text] = message_texts(edit_mapping(client, owner, own_id="4110"))

        assert f"{owner.name} eth2" in text

    def test_a_refused_interface_on_a_hidden_member_does_not_name_the_member(self, client, server):
        owner, interfaces = _linked("chassis", "refuse-hidden-member")
        hidden = Device.objects.filter(virtual_chassis=owner.virtual_chassis).exclude(pk=owner.pk).get()
        seed_legacy(interfaces["default"], 79)
        user = make_user_with_perms("refuse-hidden-member", [p for p in PERMISSIONS if p[1] is not Device])
        for action in ("view", "change"):
            user = grant(user, action, Device, constraints={"pk": owner.pk})
        client.force_login(user)
        before = domain_state()

        response = unlink_page(client, owner)

        assert response.status_code == 302
        assert domain_state() == before
        [text] = message_texts(response)
        assert hidden.name not in text

    def test_a_legacy_object_value_refuses(self, writer, server):
        owner = seed_legacy(make_device("refuse-legacy-owner"), 4300)
        before = domain_state()

        response = unlink_page(writer, owner)

        assert response.status_code == 302
        assert domain_state() == before
        assert len(message_texts(response)) == 1

    def test_a_migration_marker_refuses(self, writer, server):
        winner = make_device("refuse-winner")
        owner = seed_mapping(make_device("refuse-marker"), "default", migrated_to=winner.pk)
        before = domain_state()

        response = unlink_page(writer, owner)

        assert response.status_code == 302
        assert domain_state() == before
        assert "merged" in message_texts(response)[0]

    @pytest.mark.parametrize("owner_visible", [True, False], ids=["owner-visible", "owner-hidden"])
    def test_a_relink_to_an_id_that_another_object_holds_names_the_owner(self, client, server, owner_visible):
        owner, interfaces = _linked("device", f"refuse-owned-{owner_visible}")
        holder = seed_mapping(make_device(f"refuse-holder-{owner_visible}"), "default", own=4400)
        user = make_user_with_perms(f"refuse-owned-{owner_visible}", PERMISSIONS)
        if not owner_visible:
            from users.models import ObjectPermission

            # A change grant also discloses an object, so both stop at the edited device.
            ObjectPermission.objects.filter(users=user, object_types__model="device").delete()
            for action in ("view", "change"):
                user = grant(user, action, Device, constraints={"pk": owner.pk})
        client.force_login(user)
        before = domain_state()

        response = edit_mapping(client, owner, own_id="4400")

        assert response.status_code == 302
        assert domain_state() == before
        [text] = message_texts(response)
        assert "4400" in text
        assert (holder.name in text) is owner_visible

    def test_an_actor_who_cannot_change_one_scope_interface_is_refused_the_whole_change(self, client, server):
        owner, interfaces = _linked("chassis", "refuse-scope")
        user = make_user_with_perms("refuse-scope", [p for p in PERMISSIONS if p != ("change", Interface)])
        client.force_login(grant(user, "change", Interface, constraints={"pk": interfaces["both"].pk}))
        before = domain_state()

        response = unlink_page(client, owner)

        assert response.status_code == 302
        assert domain_state() == before
        assert "permissions do not cover" in message_texts(response)[0]

    def test_a_permission_lost_after_the_offer_refuses_the_whole_change(self, client, server):
        from users.models import ObjectPermission

        owner, interfaces = _linked("chassis", "refuse-scope-late")
        user = make_user_with_perms("refuse-scope-late", PERMISSIONS)
        client.force_login(user)
        token = offered_token(unlink_page(client, owner))
        ObjectPermission.objects.filter(users=user, actions=["change"], object_types__model="interface").delete()
        client.force_login(grant(user, "change", Interface, constraints={"pk": interfaces["both"].pk}))
        before = domain_state()

        response = _confirm(client, owner, token)

        assert domain_state() == before
        assert "scope.permission" in stale_paths(response, owner.name)

    def test_a_cleared_interface_that_leaves_the_change_scope_rolls_back_the_whole_change(self, client, server):
        owner, interfaces = _linked("device", "refuse-saved-scope")
        user = make_user_with_perms("refuse-saved-scope", [p for p in PERMISSIONS if p != ("change", Interface)])
        client.force_login(grant(user, "change", Interface, constraints=mapped_on_server_constraint("default")))
        token = offered_token(unlink_page(client, owner))
        before = domain_state()

        response = _confirm(client, owner, token)

        assert domain_state() == before
        assert any("outside your change permission" in text for text in message_texts(response))


@pytest.mark.django_db
def test_after_an_unlink_the_next_page_load_proposes_the_match_and_writes_nothing(writer, server):
    owner = make_device("unlink-proposes-again")
    give_primary_ip(owner, "203.0.113.200/24")
    register_match(server, "203.0.113.200", 4500, hostname=owner.name)
    seed_mapping(_fresh(owner), "default", own=4500)
    _confirm(writer, owner, offered_token(unlink_page(writer, owner)))
    assert mapping_summary(_fresh(owner)) == {}
    before = domain_state()

    proposal = page_link(writer, owner)

    assert domain_state() == before
    assert (proposal["state"], proposal["librenms_id"]) == ("match", 4500)
    assert proposal["token"]


@pytest.mark.django_db
def test_after_an_unlink_an_entry_of_an_unconfigured_server_does_not_hide_the_match(writer, server):
    owner = make_device("unlink-keeps-retired")
    give_primary_ip(owner, "203.0.113.201/24")
    register_match(server, "203.0.113.201", 4510, hostname=owner.name)
    seed_mapping(seed_mapping(_fresh(owner), "retired", own=4511, save=False), "default", own=4510)
    _confirm(writer, owner, offered_token(unlink_page(writer, owner)))
    assert mapping_summary(_fresh(owner)) == {"retired": {"own": 4511}}
    before = domain_state()

    response = sync_page(writer, owner)

    assert domain_state() == before
    proposal = response.context["link"]
    assert (proposal["state"], proposal["server_key"], proposal["librenms_id"]) == ("match", "default", 4510)
    assert proposal["token"]
    assert response.context["server_selection_error"] is None
    assert 'data-unlink-server="retired"' in response.content.decode()


@pytest.mark.django_db
def test_an_object_mapped_only_on_an_unconfigured_server_resolves_like_an_unmapped_object(writer, server):
    owner = make_device("only-retired")
    give_primary_ip(owner, "203.0.113.202/24")
    register_match(server, "203.0.113.202", 4520, hostname=owner.name)
    seed_mapping(_fresh(owner), "retired", own=4521, preferred=True)
    unmapped = make_device("unmapped-twin")
    before = domain_state()

    response = sync_page(writer, owner)
    requested = [sync_page(writer, obj, server_key="default").context for obj in (owner, unmapped)]

    assert domain_state() == before
    assert (response.context["server_selection_state"], response.context["link"]["server_key"]) == (
        "resolved",
        "default",
    )
    assert response.context["server_selection_warning"] == (
        "The stored preferred LibreNMS server 'retired' is not configured or usable."
        " Using installation default server 'default'."
    )
    body = response.content.decode()
    assert "Not configured" in body
    assert 'data-unlink-server="retired"' in body
    owner_state, unmapped_state = (
        (context["server_selection_state"], context["server_selection_error"]) for context in requested
    )
    assert owner_state == unmapped_state


@pytest.mark.django_db
def test_the_cancel_of_an_unlink_on_an_unconfigured_server_returns_to_the_usable_default_page(writer, server):
    owner = seed_mapping(make_device("cancel-only-retired"), "retired", own=4541)
    body = sync_page(writer, owner).content.decode()
    [href] = re.findall(r'href="([^"]*action=unlink[^"]*)"[^>]*data-unlink-server="retired"', body)
    before = domain_state()

    confirmation = writer.get(html.unescape(href)).content.decode()
    [cancel_url] = re.findall(r'<a href="([^"]*)"[^>]*>Cancel</a>', confirmation)
    cancel_url = html.unescape(cancel_url)
    response = writer.get(cancel_url)

    assert domain_state() == before
    assert cancel_url == sync_page_url(owner, server_key="default")
    assert (response.context["server_selection_state"], response.context["server_selection_error"]) == (
        "resolved",
        None,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("device_action", ["view", "change"])
def test_the_refusal_of_refused_port_values_names_no_interface_of_a_hidden_device(device_action):
    from netbox_librenms_plugin.views.sync.mapping_lifecycle import refused_interfaces_message

    shown, hidden = make_device(f"refused-shown-{device_action}"), make_device(f"refused-hidden-{device_action}")
    refused = [seed_legacy(make_interface(device, "eth0"), 71) for device in (shown, hidden)]
    user = make_user_with_perms(f"refused-scope-{device_action}", [("view", Interface)], plugin_write=False)
    user = grant(user, device_action, Device, constraints={"pk": shown.pk})

    message = refused_interfaces_message(refused, user)

    assert f"{shown.name} eth0" in message
    assert hidden.name not in message
    assert "1 outside your view scope" in message


def _connections_card(response):
    body = response.content.decode()
    start = body.index('id="librenms-connections"')
    return body[start : body.index("<!-- ", start)]


def _retired_master_chassis(server, tag, address):
    """Return master A, which syncs on default and holds an entry of an unconfigured server, and member B."""
    _chassis, (master, member) = make_virtual_chassis_members(tag)
    give_primary_ip(master, f"{address}/24")
    register_match(server, address, 4530, hostname=f"{tag}-lnms")
    seed_mapping(_fresh(master), "retired", own=4531)
    return _fresh(master), _fresh(member)


@pytest.mark.django_db
def test_the_page_of_each_chassis_member_offers_the_unlink_of_the_master(writer, server):
    master, member = _retired_master_chassis(server, "unlink-master-entry", "203.0.113.203")
    before = domain_state()

    master_page, member_page = (sync_page(writer, obj) for obj in (master, member))

    assert domain_state() == before
    for page in (master_page, member_page):
        assert (page.context["server_key"], page.context["mapping_owner_pk"]) == ("default", master.pk)
        card = _connections_card(page)
        assert f"{lifecycle_url(master)}?action=unlink&amp;server_key=retired" in card
        assert lifecycle_url(member) not in card


@pytest.mark.django_db
def test_a_chassis_with_misplaced_mappings_offers_only_the_move_to_the_master(writer, server):
    master, member = _retired_master_chassis(server, "unlink-misplaced", "203.0.113.205")
    seed_mapping(member, "old", own=4532)
    before = domain_state()

    pages = [sync_page(writer, obj) for obj in (master, member)]
    confirmations = [unlink_page(writer, obj, server_key=key) for obj, key in ((master, "retired"), (member, "old"))]

    assert domain_state() == before
    for page in pages:
        assert page.context["chassis_owner_problem"]["problem"] == "misplaced"
        body = page.content.decode()
        assert "data-unlink-server" not in body
        assert 'id="librenms-move-to-master"' in body
    for confirmation in confirmations:
        assert confirmation.status_code == 409
        assert html.escape(MISPLACED_MESSAGE) in confirmation.content.decode()


@pytest.mark.django_db
def test_the_unlink_of_a_member_that_is_not_the_master_refuses(writer, server):
    master, member = _retired_master_chassis(server, "unlink-not-owner", "203.0.113.206")
    before = domain_state()

    confirmation = unlink_page(writer, member, server_key="retired")

    assert domain_state() == before
    assert confirmation.status_code == 409
    assert html.escape(NOT_OWNER_MESSAGE) in confirmation.content.decode()
    assert mapping_summary(_fresh(master)) == {"retired": {"own": 4531}}


@pytest.mark.django_db
def test_an_unlink_on_a_chassis_without_a_master_refuses(writer, server):
    owner, interfaces = _linked("chassis", "unlink-no-master")
    token = offered_token(unlink_page(writer, owner))
    VirtualChassis.objects.filter(pk=owner.virtual_chassis_id).update(master=None)
    before = domain_state()

    page, confirmed = unlink_page(writer, owner), _confirm(writer, owner, token)

    assert domain_state() == before
    # A plain GET shows the refusal on the page; a redirect would return to the same refused URL.
    assert page.status_code == 409
    assert html.escape(NO_MASTER_MESSAGE) in page.content.decode()
    assert confirmed.status_code == 302
    assert NO_MASTER_MESSAGE in message_texts(confirmed)
    assert _ports(interfaces)["both"] == {"default": {"own": 5100}, "other": {"own": 5200}}


@transactional_db_with_all_apps()
def test_an_unlink_whose_chassis_master_changes_before_the_lock_is_stale(client, server):
    """The owner check passes; the master changes before the chassis lock, so the locked chassis has no owner."""
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change

    owner, interfaces = _linked("chassis", "unlink-new-master")
    other_member = Device.objects.filter(virtual_chassis_id=owner.virtual_chassis_id).exclude(pk=owner.pk).get()
    client.force_login(make_user_with_perms("unlink-new-master", PERMISSIONS))
    token = offered_token(unlink_page(client, owner))
    changed = []

    def change_the_master_before_the_chassis_lock(execute, sql, params, many, context):
        if not changed and 'FROM "dcim_virtualchassis"' in sql and "FOR UPDATE" in sql:
            changed.append(True)
            with second_connection() as other:
                commit_row_change(other, VirtualChassis, owner.virtual_chassis_id, {"master_id": other_member.pk})
        return execute(sql, params, many, context)

    with connection.execute_wrapper(change_the_master_before_the_chassis_lock):
        response = _confirm(client, owner, token)

    assert changed
    assert "assumptions.chassis" in stale_paths(response, owner.name)
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert _ports(interfaces)["both"] == {"default": {"own": 5100}, "other": {"own": 5200}}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("query", "plugin_write", "guidance"),
    [({}, True, "librenms-connections"), ({"server_key": "retired"}, False, "librenms-server-selection-recovery")],
)
def test_the_owner_guidance_does_not_name_a_master_outside_the_view_scope(
    client, server, query, plugin_write, guidance
):
    master, member = _retired_master_chassis(server, "hidden-master-entry", "203.0.113.204")
    user = make_user_with_perms(
        f"owner-scope-{plugin_write}",
        [("view", Device), ("change", Device)],
        constraints={"pk": member.pk},
        plugin_write=plugin_write,
    )
    if not plugin_write:
        user = grant(user, "view", LibreNMSSettings, name="owner-scope-plugin-view")
    client.force_login(user)
    before = domain_state()

    body = sync_page(client, member, **query).content.decode()

    assert domain_state() == before
    assert master.name not in body
    assert sync_page_url(master) not in body
    assert lifecycle_url(master) not in body
    assert 'data-mapping-owner="restricted"' in body[body.index(f'id="{guidance}"') :]


@pytest.mark.django_db
@pytest.mark.parametrize("count", [1, 1000, 5000])
def test_the_token_of_a_large_cascade_fits_the_token_limit(writer, server, count):
    owner = seed_mapping(make_device(f"unlink-large-{count}"), "default", own=4600)
    rows = []
    for index in range(count):
        interface = Interface(device=owner, name=f"ge-0/0/{index}", type="other")
        rows.append(seed_mapping(interface, "default", own=100000 + index, save=False))
    Interface.objects.bulk_create(rows, batch_size=1000)

    token = offered_token(unlink_page(writer, owner))

    assert len(token) <= intent.MAX_TOKEN_LENGTH
    assert _signed_operation(token)["effects"]["interfaces"]["count"] == count


@pytest.mark.django_db
def test_the_token_holds_only_the_subject_and_bound_values(client, server):
    """A signed payload is readable, so it names no other object; a hidden scope member offers no token."""
    owner, interfaces = _linked("chassis", "unlink-disclosure")
    user = make_user_with_perms("unlink-disclosure", PERMISSIONS)
    client.force_login(user)

    payload = signing.loads(
        offered_token(unlink_page(client, owner)).partition(":")[2],
        salt=f"{intent.SALT_NAMESPACE}:mapping_lifecycle",
    )
    operation = payload["operation"]
    assumptions, effects = operation["assumptions"], operation["effects"]

    assert payload["subject"] == ["dcim.device", owner.pk]
    assert operation["identity"] == {"model": "dcim.device", "pk": owner.pk, "server": "default"}
    assert {key: assumptions["entry"][key] for key in ("own_id", "oob_id", "oob_type")} == {
        "own_id": 4100,
        "oob_id": 4101,
        "oob_type": "idrac",
    }
    assert len(assumptions["entry"]["digest"]) == 64
    assert assumptions["membership"]["count"] == 2 and len(assumptions["membership"]["digest"]) == 64
    assert effects["interfaces"]["count"] == 2 and len(effects["interfaces"]["digest"]) == 64
    assert effects["clears_preference"] is True
    assert {key for key in assumptions} == {"scoped", "migrated", "entry", "membership", "refused_interfaces"}
    from users.models import ObjectPermission

    ObjectPermission.objects.filter(users=user, object_types__model="device").delete()
    # The second chassis member is outside the view and the change scope now.
    for action in ("view", "change"):
        user = grant(user, action, Device, constraints={"pk": owner.pk})
    client.force_login(user)

    hidden = unlink_page(client, owner)

    assert hidden.status_code == 302
    assert "permissions do not cover" in message_texts(hidden)[0]


@transactional_db_with_all_apps()
def test_a_stale_unlink_sends_no_event(client, server, flushed_events):
    owner, interfaces = _linked("device", "unlink-stale-event")
    client.force_login(make_user_with_perms("unlink-stale-event", PERMISSIONS))
    token = offered_token(unlink_page(client, owner))
    seed_mapping(_fresh(interfaces["default"]), "default", own=5198)
    flushed_events.clear()

    _confirm(client, owner, token)

    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert flushed_events == []


@transactional_db_with_all_apps()
def test_a_refused_unlink_write_sends_no_event(client, server, flushed_events):
    """The cleared interfaces leave the change scope, so the whole savepoint rolls back with its events."""
    owner, interfaces = _linked("device", "unlink-refused-event")
    user = make_user_with_perms("unlink-refused-event", [p for p in PERMISSIONS if p != ("change", Interface)])
    client.force_login(grant(user, "change", Interface, constraints=mapped_on_server_constraint("default")))
    token = offered_token(unlink_page(client, owner))
    flushed_events.clear()

    _confirm(client, owner, token)

    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert flushed_events == []


@transactional_db_with_all_apps()
def test_an_applied_unlink_sends_the_events_of_the_object_and_the_cleared_interfaces(client, server, flushed_events):
    owner, interfaces = _linked("device", "unlink-event")
    client.force_login(make_user_with_perms("unlink-event", PERMISSIONS))
    token = offered_token(unlink_page(client, owner))
    flushed_events.clear()

    _confirm(client, owner, token)

    assert sorted(flushed_events) == sorted(
        [("device", owner.pk), ("interface", interfaces["both"].pk), ("interface", interfaces["default"].pk)]
    )


@transactional_db_with_all_apps()
def test_a_port_written_on_a_scope_interface_after_the_offer_makes_the_unlink_stale(client, server):
    """The port writer holds its row while the unlink waits for the interface locks, then commits first."""
    owner, interfaces = _linked("device", "unlink-port-race")
    client.force_login(make_user_with_perms("unlink-port-race", PERMISSIONS))
    token = offered_token(unlink_page(client, owner))
    # The same builder that the interface sync writes a port with.
    port = seed_mapping(Interface(), "default", own=5150, save=False)

    response = commit_when_waited(
        lambda other: seed_mapping_row(interfaces["none"], port, connection=other),
        lambda: _confirm(client, owner, token),
    )

    assert {"effects.interfaces.count", "effects.interfaces.digest"} <= stale_paths(response, owner.name)
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert mapping_summary(_fresh(interfaces["none"])) == {"default": {"own": 5150}}
    assert mapping_summary(_fresh(interfaces["default"])) == {"default": {"own": 5101}}


@transactional_db_with_all_apps()
def test_an_unlink_whose_device_moved_before_the_lock_retries_and_is_stale(client, server):
    """The first attempt locks the old chassis and refuses; the new attempt locks the new one and sees the move."""
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change

    owner, _interfaces = _linked("chassis", "unlink-moved")
    other_chassis, _members = make_virtual_chassis_members("unlink-moved-to", count=1)
    client.force_login(make_user_with_perms("unlink-moved", PERMISSIONS))
    token = offered_token(unlink_page(client, owner))
    chassis_locks = []

    def move_before_the_first_chassis_lock(execute, sql, params, many, context):
        if 'FROM "dcim_virtualchassis"' in sql and "FOR UPDATE" in sql:
            if not chassis_locks:
                with second_connection() as other:
                    commit_row_change(
                        other, Device, owner.pk, {"virtual_chassis_id": other_chassis.pk, "vc_position": 5}
                    )
            chassis_locks.append(params[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(move_before_the_first_chassis_lock):
        response = _confirm(client, owner, token)

    # The refused attempt locked the old chassis; the new transaction locked the new one.
    assert chassis_locks == [owner.virtual_chassis_id, other_chassis.pk]
    # In the new chassis the device is not the master, so the locked chassis gives it no mapping ownership.
    assert "assumptions.chassis" in stale_paths(response, owner.name)
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100


@pytest.mark.django_db
class TestTheUnlinkRoute:
    """The route answers that the removed RemoveServerMappingView answered, through the unlink confirmation."""

    def test_the_change_record_holds_the_before_state_and_the_route_returns_to_the_tab(self, writer, server):
        from core.models import ObjectChange
        from django.contrib.contenttypes.models import ContentType

        from netbox_librenms_plugin.tests.mapping_fixtures import mapping_from_change_record

        owner = seed_mapping(make_device("unlink-record"), "default", own=4700, save=False)
        seed_mapping(owner, "retired", own=4701)
        last_updated = Device.objects.values_list("last_updated", flat=True).get(pk=owner.pk)
        token = offered_token(unlink_page(writer, owner, "retired", tab="interfaces"))

        response = writer.post(
            lifecycle_url(owner), {"server_key": "retired", "tab": "interfaces", intent.FIELD: token}
        )

        assert response.url.endswith("?tab=interfaces")
        assert Device.objects.values_list("last_updated", flat=True).get(pk=owner.pk) > last_updated
        change = ObjectChange.objects.get(
            changed_object_type=ContentType.objects.get_for_model(Device), changed_object_id=owner.pk, action="update"
        )
        before = mapping_from_change_record(change, before=True)
        after = mapping_from_change_record(change, before=False)
        assert set(before) == {"default", "retired"} and set(after) == {"default"}

    def test_an_unsupported_object_type_is_not_found(self, writer, server):
        from django.urls import reverse

        owner = seed_mapping(make_device("unlink-rack"), "default", own=4710)
        url = reverse(
            "plugins:netbox_librenms_plugin:mapping_lifecycle", kwargs={"object_type": "rack", "pk": owner.pk}
        )

        assert writer.get(url, {"action": "unlink", "server_key": "default"}).status_code == 404
        assert writer.post(url, {"server_key": "default"}).status_code == 404

    @pytest.mark.parametrize("server_key", ["", "_preferred_server"])
    def test_a_missing_or_reserved_server_key_is_refused(self, writer, server, server_key):
        owner = seed_mapping(make_device(f"unlink-key-{server_key}"), "default", own=4720)

        response = unlink_page(writer, owner, server_key)

        assert response.status_code == 302
        assert len(message_texts(response)) == 1
        assert mapping_summary(_fresh(owner)) == {"default": {"own": 4720}}

    def test_a_server_without_an_entry_has_nothing_to_unlink(self, writer, server):
        owner = seed_mapping(make_device("unlink-absent"), "default", own=4730)

        response = unlink_page(writer, owner, "retired")

        assert response.status_code == 302
        assert "removes or replaces no LibreNMS ID" in message_texts(response)[0]

    @pytest.mark.parametrize("failure", ["validation", "unexpected"])
    def test_a_save_failure_rolls_back_the_whole_unlink(self, writer, server, failure):
        """A validation error is reported; any other error propagates; both leave every row as it was."""
        from django.core.exceptions import ValidationError
        from django.db.models.signals import pre_save

        owner, interfaces = _linked("device", f"unlink-failure-{failure}")
        token = offered_token(unlink_page(writer, owner))
        before = domain_state()

        def reject_save(sender, instance, **kwargs):
            if instance.pk == owner.pk:
                if failure == "validation":
                    raise ValidationError({"custom_field_data": ["mapping rejected"]})
                raise RuntimeError("database write failed")

        pre_save.connect(reject_save, sender=Device, weak=False)
        try:
            if failure == "validation":
                response = _confirm(writer, owner, token)
                assert any("was not saved" in text for text in message_texts(response))
            else:
                with pytest.raises(RuntimeError, match="database write failed"):
                    _confirm(writer, owner, token)
        finally:
            pre_save.disconnect(reject_save, sender=Device)

        assert domain_state() == before

    def test_two_tokens_in_one_request_refuse(self, writer, server):
        owner, _interfaces = _linked("device", "unlink-two-tokens")
        token = offered_token(unlink_page(writer, owner))
        other = offered_token(edit_mapping(writer, owner, own_id="4799"))
        before = domain_state()

        response = writer.post(lifecycle_url(owner), {"server_key": "default", intent.FIELD: [token, other]})

        assert domain_state() == before
        assert len(message_texts(response)) == 1


@transactional_db_with_all_apps()
@pytest.mark.parametrize("check_at_save", [True, False], ids=["in-save", "at-commit"])
def test_a_lock_conflict_of_the_unlink_write_gives_the_try_again_answer(client, server, caplog, check_at_save):
    """The change record's user foreign key meets a real 55P03 while another session holds the user row."""
    from contextlib import ExitStack

    from django.contrib.auth import get_user_model

    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout
    from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

    owner, interfaces = _linked("device", f"unlink-locked-{check_at_save}")
    user = make_user_with_perms(f"unlink-locked-{check_at_save}", PERMISSIONS)
    client.force_login(user)
    token = offered_token(unlink_page(client, owner))

    def immediate_checks(execute, sql, params, many, context):
        if sql.startswith('UPDATE "dcim_device"'):
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        return execute(sql, params, many, context)

    with caplog.at_level("ERROR"), second_connection() as other, ExitStack() as stack:
        lock_row(other, get_user_model(), user.pk)
        stack.enter_context(lock_timeout(200))
        if check_at_save:
            stack.enter_context(connection.execute_wrapper(immediate_checks))
        response = _confirm(client, owner, token)

    assert response.status_code == 302
    assert message_texts(response) == [TRY_AGAIN_MESSAGE]
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert _ports(interfaces)["default"] == {"default": {"own": 5101}}
    assert [record.getMessage() for record in caplog.records if record.levelname == "ERROR"] == []


@transactional_db_with_all_apps()
def test_a_stale_host_change_sends_no_event(client, server, flushed_events):
    owner, interfaces = _linked("device", "host_change-stale-event")
    client.force_login(make_user_with_perms("host_change-stale-event", PERMISSIONS))
    token = offered_token(edit_mapping(client, owner, own_id="4110"))
    seed_mapping(_fresh(interfaces["default"]), "default", own=5198)
    flushed_events.clear()

    _confirm(client, owner, token)

    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert flushed_events == []


@transactional_db_with_all_apps()
def test_a_refused_host_change_write_sends_no_event(client, server, flushed_events):
    """The cleared interfaces leave the change scope, so the whole savepoint rolls back with its events."""
    owner, interfaces = _linked("device", "host_change-refused-event")
    user = make_user_with_perms("host_change-refused-event", [p for p in PERMISSIONS if p != ("change", Interface)])
    client.force_login(grant(user, "change", Interface, constraints=mapped_on_server_constraint("default")))
    token = offered_token(edit_mapping(client, owner, own_id="4110"))
    flushed_events.clear()

    _confirm(client, owner, token)

    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert flushed_events == []


@transactional_db_with_all_apps()
def test_an_applied_host_change_sends_the_events_of_the_object_and_the_cleared_interfaces(
    client, server, flushed_events
):
    owner, interfaces = _linked("device", "host_change-event")
    client.force_login(make_user_with_perms("host_change-event", PERMISSIONS))
    token = offered_token(edit_mapping(client, owner, own_id="4110"))
    flushed_events.clear()

    _confirm(client, owner, token)

    assert sorted(flushed_events) == sorted(
        [("device", owner.pk), ("interface", interfaces["both"].pk), ("interface", interfaces["default"].pk)]
    )


@transactional_db_with_all_apps()
def test_a_port_written_on_a_scope_interface_after_the_offer_makes_the_host_change_stale(client, server):
    """The port writer holds its row while the host_change waits for the interface locks, then commits first."""
    owner, interfaces = _linked("device", "host_change-port-race")
    client.force_login(make_user_with_perms("host_change-port-race", PERMISSIONS))
    token = offered_token(edit_mapping(client, owner, own_id="4110"))
    # The same builder that the interface sync writes a port with.
    port = seed_mapping(Interface(), "default", own=5150, save=False)

    response = commit_when_waited(
        lambda other: seed_mapping_row(interfaces["none"], port, connection=other),
        lambda: _confirm(client, owner, token),
    )

    assert {"effects.interfaces.count", "effects.interfaces.digest"} <= stale_paths(response, owner.name)
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert mapping_summary(_fresh(interfaces["none"])) == {"default": {"own": 5150}}
    assert mapping_summary(_fresh(interfaces["default"])) == {"default": {"own": 5101}}


@transactional_db_with_all_apps()
def test_a_host_change_whose_device_moved_before_the_lock_retries_and_is_stale(client, server):
    """The first attempt locks the old chassis and refuses; the new attempt locks the new one and sees the move."""
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change

    owner, _interfaces = _linked("chassis", "host_change-moved")
    other_chassis, _members = make_virtual_chassis_members("host_change-moved-to", count=1)
    client.force_login(make_user_with_perms("host_change-moved", PERMISSIONS))
    token = offered_token(edit_mapping(client, owner, own_id="4110"))
    chassis_locks = []

    def move_before_the_first_chassis_lock(execute, sql, params, many, context):
        if 'FROM "dcim_virtualchassis"' in sql and "FOR UPDATE" in sql:
            if not chassis_locks:
                with second_connection() as other:
                    commit_row_change(
                        other, Device, owner.pk, {"virtual_chassis_id": other_chassis.pk, "vc_position": 5}
                    )
            chassis_locks.append(params[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(move_before_the_first_chassis_lock):
        response = _confirm(client, owner, token)

    # The refused attempt locked the old chassis; the new transaction locked the new one.
    assert chassis_locks == [owner.virtual_chassis_id, other_chassis.pk]
    # In the new chassis the device is not the master, so the locked chassis gives it no mapping ownership.
    assert "assumptions.chassis" in stale_paths(response, owner.name)
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100


@transactional_db_with_all_apps()
@pytest.mark.parametrize("check_at_save", [True, False], ids=["in-save", "at-commit"])
def test_a_lock_conflict_of_the_host_change_write_gives_the_try_again_answer(client, server, caplog, check_at_save):
    """The change record's user foreign key meets a real 55P03 while another session holds the user row."""
    from contextlib import ExitStack

    from django.contrib.auth import get_user_model

    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout
    from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

    owner, interfaces = _linked("device", f"host_change-locked-{check_at_save}")
    user = make_user_with_perms(f"host_change-locked-{check_at_save}", PERMISSIONS)
    client.force_login(user)
    token = offered_token(edit_mapping(client, owner, own_id="4110"))

    def immediate_checks(execute, sql, params, many, context):
        if sql.startswith('UPDATE "dcim_device"'):
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        return execute(sql, params, many, context)

    with caplog.at_level("ERROR"), second_connection() as other, ExitStack() as stack:
        lock_row(other, get_user_model(), user.pk)
        stack.enter_context(lock_timeout(200))
        if check_at_save:
            stack.enter_context(connection.execute_wrapper(immediate_checks))
        response = _confirm(client, owner, token)

    assert response.status_code == 302
    assert message_texts(response) == [TRY_AGAIN_MESSAGE]
    assert mapping_summary(_fresh(owner))["default"]["own"] == 4100
    assert _ports(interfaces)["default"] == {"default": {"own": 5101}}
    assert [record.getMessage() for record in caplog.records if record.levelname == "ERROR"] == []


@pytest.mark.django_db
class TestTheHostChangeRoute:
    """The route answers that the removed RemoveServerMappingView answered, through the host_change confirmation."""

    @pytest.mark.parametrize("failure", ["validation", RuntimeError, ValueError])
    def test_a_save_failure_rolls_back_the_whole_host_change(self, writer, server, failure):
        """A validation error is reported; any other error propagates; both leave every row as it was."""
        from dcim.models import Interface
        from django.core.exceptions import ValidationError
        from django.db.models.signals import pre_save

        owner, interfaces = _linked("device", "host_change-failure")
        token = offered_token(edit_mapping(writer, owner, own_id="4110"))
        before = domain_state()

        def reject_save(sender, instance, **kwargs):
            # The owner and the first scope interface (pk order) are written before this one fails.
            if instance.pk == interfaces["default"].pk:
                if failure == "validation":
                    raise ValidationError({"custom_field_data": ["mapping rejected"]})
                raise failure("database write failed")

        pre_save.connect(reject_save, sender=Interface, weak=False)
        try:
            if failure == "validation":
                response = _confirm(writer, owner, token)
                assert any("was not saved" in text for text in message_texts(response))
            else:
                with pytest.raises(failure, match="database write failed"):
                    _confirm(writer, owner, token)
        finally:
            pre_save.disconnect(reject_save, sender=Interface)

        assert domain_state() == before

    def test_two_tokens_in_one_request_refuse(self, writer, server):
        owner, _interfaces = _linked("device", "host_change-two-tokens")
        token = offered_token(edit_mapping(writer, owner, own_id="4110"))
        other = offered_token(edit_mapping(writer, owner, own_id="4799"))
        before = domain_state()

        response = writer.post(lifecycle_url(owner), {"server_key": "default", intent.FIELD: [token, other]})

        assert domain_state() == before
        assert len(message_texts(response)) == 1
