"""
Link through the real routes: the sync page and the status lists propose a match, and only a confirmed Link stores it.

Each test mints its token through the page that offers it, posts it over HTTP, and reads the real database.
"""

from html import unescape
from urllib.parse import quote

import netaddr
import pytest
from dcim.models import Device, VirtualChassis
from django.test import Client
from django.urls import reverse
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.confirmation_intent import FIELD
from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.mapping_owner import MISPLACED_MESSAGE, NO_MASTER_MESSAGE

from netbox_librenms_plugin.tests._html_helpers import element_html, open_tags
from netbox_librenms_plugin.tests.claim_race_helpers import run_librenms_id_claim_race
from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    make_cluster,
    make_device,
    make_virtual_chassis,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.link_intent_helpers import (
    edit_mapping,
    give_primary_ip,
    lifecycle_url,
    link,
    link_selected,
    message_texts,
    offered_token,
    page_link,
    page_token,
    register_match,
    rendered_link_form,
    stale_paths,
    status_list,
    sync_page,
    unlink_page,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    mapping_summary,
    seed_malformed_entry,
    seed_mapping,
    seed_mapping_row,
    unmapped_only_constraint,
)
from netbox_librenms_plugin.tests.view_test_helpers import domain_state, grant, make_user_with_perms
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

PERMISSIONS = [
    ("view", Device),
    ("change", Device),
    ("view", VirtualMachine),
    ("change", VirtualMachine),
]
KINDS = pytest.mark.parametrize("kind", ["device", "virtualmachine"])
# Entries that the mapping editor refuses: an unreadable own ID, and a key that no writer stores.
UNREADABLE_ENTRIES = pytest.mark.parametrize(
    "entry",
    [{"id": "broken"}, {"note": "hand edit"}, {"oob": {"id": 9990, "type": "ilo"}, "_migrated_to": 5}],
    ids=["unreadable-id", "unknown-key", "marker-not-a-dict-beside-an-oob-id"],
)


@pytest.fixture
def server(settings, librenms_server):
    configure_librenms_servers(
        settings,
        {
            key: {"display_name": f"{key.title()} LibreNMS", "librenms_url": librenms_server.url, "api_token": "t"}
            for key in ("default", "other")
        },
    )
    return librenms_server


@pytest.fixture
def linker(client):
    client.force_login(make_user_with_perms("link-writer", PERMISSIONS))
    return client


def _object(kind, name, *, cluster=None):
    if kind == "device":
        return make_device(name)
    return make_vm(name, cluster or make_cluster(f"{name}-cluster"))


def _matched(kind, name, server, address, librenms_id, **extra):
    """Return an unlinked object whose primary IP *address* the LibreNMS fake matches as *librenms_id*."""
    obj = _object(kind, name, **extra)
    give_primary_ip(obj, f"{address}/24")
    register_match(server, address, librenms_id, hostname=name)
    return obj


def _change_records(obj):
    from core.models import ObjectChange
    from django.contrib.contenttypes.models import ContentType

    return ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(type(obj)), changed_object_id=obj.pk
    ).count()


def _fresh(obj):
    return type(obj).objects.get(pk=obj.pk)


def _merged_with_oob(winner, oob_id):
    """Return the hand-edited entry of a donor merged into *winner* that later got the OOB link *oob_id*."""
    from netbox_librenms_plugin.server_mappings import MIGRATED_TO_FIELD

    marker = {"device_id": winner.pk, "server_key": "default", "at": "2026-11-01T00:00:00Z"}
    return {"oob": {"id": oob_id, "type": "idrac"}, MIGRATED_TO_FIELD: marker}


@pytest.mark.django_db
def test_the_primary_ip_helper_keeps_the_address_type_that_netbox_loads():
    # NetBox 4.4 IPAddress.family (read on delete and in Device.clean) raises on a str address.
    ip = give_primary_ip(make_device("typed-address"), "198.51.100.40/24")

    assert isinstance(ip.address, netaddr.IPNetwork)


@pytest.mark.parametrize("separator", ["\f", "\r", "\v", "\x1c", "\u2028"])
def test_the_element_helper_reads_lines_as_the_html_parser_does(separator):
    """A line break that is not a newline must not move the element offsets onto a sibling."""
    assert element_html(f"x{separator}<span>outside</span>\n<div id=x>inside</div>", "x") == "<div id=x>inside</div>"


def test_the_element_helper_ends_a_self_closing_element_after_a_quoted_greater_than_sign():
    """A ">" in a quoted attribute value does not end a self-closing element."""
    assert element_html('<svg><path id=x aria-label="a>b" /></svg>', "x") == '<path id=x aria-label="a>b" />'


@pytest.mark.parametrize("container", ["textarea", "title", "script", "template"])
def test_the_element_helper_skips_an_element_in_text_or_inert_content(container):
    """A browser reads textarea, title and script content as text, and template content is not in the document."""
    html = f"<{container}><div id=x>example</div></{container}><div id=x>actual</div>"
    assert element_html(html, "x") == "<div id=x>actual</div>"


@pytest.mark.parametrize("text", ["textarea", "title"])
def test_the_element_helper_reads_a_text_element_in_a_template_as_text(text):
    """A text element in a template holds an end tag of the template as text, so the template continues."""
    html = f"<template><{text}></template></{text}><div id=x>inert</div></template><div id=x>live</div>"
    assert element_html(html, "x") == "<div id=x>live</div>"


@pytest.mark.django_db
@KINDS
class TestLinkOnTheSyncPage:
    def test_an_unchanged_match_links_and_records_the_change(self, linker, server, kind):
        obj = _matched(kind, f"link-applies-{kind}", server, "203.0.113.10", 8100)
        changes = _change_records(obj)

        response = link(linker, obj, [page_token(linker, obj)])

        assert response.status_code == 302
        assert mapping_summary(_fresh(obj)) == {"default": {"own": 8100}}
        assert _change_records(obj) == changes + 1
        assert page_link(linker, obj) is None

    @pytest.mark.parametrize(
        ("fact", "path"),
        [
            ("primary_ip_changed", "assumptions.inputs.primary_ip4.address"),
            ("primary_ip_replaced", "assumptions.inputs.primary_ip4.pk"),
            ("another_object_took_the_id", "assumptions.refusal"),
            ("linked_meanwhile", "assumptions.own_id"),
        ],
    )
    def test_a_relevant_change_is_stale_and_writes_nothing(self, linker, server, kind, fact, path):
        from ipam.models import IPAddress

        obj = _matched(kind, f"link-stale-{kind}-{fact}", server, "203.0.113.20", 8200)
        token = page_token(linker, obj)
        if fact == "primary_ip_changed":
            IPAddress.objects.filter(pk=obj.primary_ip4_id).update(address="203.0.113.21/24")
        elif fact == "primary_ip_replaced":
            give_primary_ip(_fresh(obj), "203.0.113.22/24")
        elif fact == "another_object_took_the_id":
            seed_mapping(_object(kind, f"link-owner-{kind}"), "default", own=8200)
        else:
            seed_mapping(_fresh(obj), "default", own=8201)
        before = domain_state()

        response = link(linker, obj, [token])

        assert domain_state() == before
        assert path in stale_paths(response, obj.name)

    @pytest.mark.parametrize("tokens", [["mapping_lifecycle:tampered"], "stale"])
    def test_the_page_after_a_refused_link_proposes_the_match_again(self, linker, server, kind, tokens):
        obj = _matched(kind, f"link-refused-{kind}-{len(tokens)}", server, "203.0.113.40", 8400)
        if tokens == "stale":
            from ipam.models import IPAddress

            tokens = [page_token(linker, obj)]
            IPAddress.objects.filter(pk=obj.primary_ip4_id).update(address="203.0.113.41/24")
            register_match(server, "203.0.113.41", 8401, hostname=obj.name)

        response = link(linker, obj, tokens)
        page = linker.get(response.url)

        assert mapping_summary(_fresh(obj)) == {}
        assert page.status_code == 200
        assert page.context["link"]["token"]

    def test_a_new_primary_ip_after_a_name_match_is_stale(self, linker, server, kind):
        """The primary IP probe comes first, so an address that appears after a name match can match elsewhere."""
        obj = _object(kind, f"link-by-name-{kind}")
        register_match(server, obj.name, 8300, hostname=obj.name)
        link_proposal = page_link(linker, obj)
        assert link_proposal["matched_by"] == "name"
        give_primary_ip(_fresh(obj), "203.0.113.30/24")
        before = domain_state()

        response = link(linker, obj, [link_proposal["token"]])

        assert domain_state() == before
        assert "assumptions.inputs.primary_ip4" in stale_paths(response, obj.name)

    def test_a_dual_stack_object_links_through_its_ipv4_primary(self, linker, server, kind):
        obj = _matched(kind, f"link-dual-v4-{kind}", server, "203.0.113.70", 8500)
        give_primary_ip(_fresh(obj), "2001:db8::70/64")

        response = link(linker, obj, [page_token(linker, obj)])

        assert response.status_code == 302
        assert mapping_summary(_fresh(obj)) == {"default": {"own": 8500}}

    def test_a_changed_ipv4_primary_after_an_ipv6_match_is_stale(self, linker, server, kind):
        """The IPv4 probe comes first, so its new address can match another LibreNMS device."""
        from ipam.models import IPAddress

        obj = _object(kind, f"link-dual-v6-{kind}")
        ip4 = give_primary_ip(obj, "203.0.113.80/24")
        give_primary_ip(_fresh(obj), "2001:db8::80/64")
        register_match(server, "2001%3Adb8%3A%3A80", 8600, hostname=obj.name)
        token = page_token(linker, obj)
        IPAddress.objects.filter(pk=ip4.pk).update(address="203.0.113.81/24")
        before = domain_state()

        response = link(linker, obj, [token])

        assert domain_state() == before
        assert "assumptions.inputs.primary_ip4.address" in stale_paths(response, obj.name)

    def test_primaries_that_name_two_devices_offer_no_link_and_write_nothing(self, linker, server, kind):
        obj = _matched(kind, f"link-dual-conflict-{kind}", server, "203.0.113.90", 8700)
        give_primary_ip(_fresh(obj), "2001:db8::90/64")
        register_match(server, "2001%3Adb8%3A%3A90", 8701, hostname=obj.name)
        before = domain_state()

        link_proposal = page_link(linker, obj)

        assert (link_proposal["state"], link_proposal["token"]) == ("conflict", None)
        assert domain_state() == before

    def test_primaries_that_name_one_device_offer_its_link(self, linker, server, kind):
        obj = _matched(kind, f"link-dual-agree-{kind}", server, "203.0.113.91", 8710)
        give_primary_ip(_fresh(obj), "2001:db8::91/64")
        register_match(server, "2001%3Adb8%3A%3A91", 8710, hostname=obj.name)

        response = link(linker, obj, [page_token(linker, obj)])

        assert response.status_code == 302
        assert mapping_summary(_fresh(obj)) == {"default": {"own": 8710}}
        assert "/api/v0/devices/2001%3Adb8%3A%3A91" in [request["path"] for request in server.requests]

    def test_an_ipv6_dns_name_change_after_an_ipv4_dns_name_match_is_stale(self, linker, server, kind):
        """A DNS name match asks both DNS names, so a token binds both."""
        from ipam.models import IPAddress

        obj = _object(kind, f"link-dns6-{kind}")
        ip4 = give_primary_ip(obj, "203.0.113.110/24")
        ip6 = give_primary_ip(_fresh(obj), "2001:db8::110/64")
        IPAddress.objects.filter(pk=ip4.pk).update(dns_name=f"v4-{kind}.example.net")
        IPAddress.objects.filter(pk=ip6.pk).update(dns_name=f"v6-{kind}.example.net")
        register_match(server, f"v4-{kind}.example.net", 8730, hostname=obj.name)
        link_proposal = page_link(linker, obj)
        assert link_proposal["matched_by"] == "DNS name"
        IPAddress.objects.filter(pk=ip6.pk).update(dns_name=f"v6-other-{kind}.example.net")
        before = domain_state()

        response = link(linker, obj, [link_proposal["token"]])

        assert domain_state() == before
        assert "assumptions.inputs.dns_name6" in stale_paths(response, obj.name)

    @pytest.mark.parametrize("change", ["added_other_device", "added_same_device", "changed", "removed"])
    def test_an_ipv6_change_after_an_ipv4_match_is_stale(self, linker, server, kind, change):
        """Every lookup asks both primary addresses, so a token binds both rows."""
        from ipam.models import IPAddress

        obj = _matched(kind, f"link-v6-{change}-{kind}", server, "203.0.113.100", 8720)
        if change in ("changed", "removed"):
            ip6 = give_primary_ip(_fresh(obj), "2001:db8::100/64")
            register_match(server, "2001%3Adb8%3A%3A100", 8720, hostname=obj.name)
        token = page_token(linker, obj)
        if change == "added_other_device":
            give_primary_ip(_fresh(obj), "2001:db8::101/64")
            register_match(server, "2001%3Adb8%3A%3A101", 8721, hostname=obj.name)
        elif change == "added_same_device":
            give_primary_ip(_fresh(obj), "2001:db8::102/64")
            register_match(server, "2001%3Adb8%3A%3A102", 8720, hostname=obj.name)
        elif change == "changed":
            IPAddress.objects.filter(pk=ip6.pk).update(address="2001:db8::103/64")
        else:
            type(obj).objects.filter(pk=obj.pk).update(primary_ip6=None)
        before = domain_state()

        response = link(linker, obj, [token])

        assert domain_state() == before
        assert any(path.startswith("assumptions.inputs.primary_ip6") for path in stale_paths(response, obj.name))

    def test_a_match_that_another_object_owns_offers_no_link(self, linker, server, kind):
        obj = _matched(kind, f"link-owned-{kind}", server, "203.0.113.40", 8400)
        owner = seed_mapping(_object(kind, f"link-owned-by-{kind}"), "default", own=8400)

        proposal = page_link(linker, obj)

        assert proposal["state"] == "owned"
        assert proposal["token"] is None
        assert owner.name in proposal["owner_label"]


@pytest.mark.django_db
class TestLinkWritesOnTheStoredMapping:
    def test_the_link_keeps_the_oob_entry_and_the_other_servers(self, linker, server):
        device = _matched("device", "link-keeps-entries", server, "203.0.113.120", 9800)
        seed_mapping(_fresh(device), "default", oob=9801, oob_type="idrac")
        seed_mapping(_fresh(device), "other", own=9802)

        link(linker, device, [page_token(linker, device)])

        assert mapping_summary(_fresh(device)) == {
            "default": {"own": 9800, "oob": 9801, "oob_type": "idrac"},
            "other": {"own": 9802},
        }

    def test_a_link_that_adds_a_second_mapping_keeps_the_first_server_preferred(self, linker, server):
        """The page without a server_key opens the preferred server, which stays the one linked first."""
        device = _matched("device", "link-keeps-preferred", server, "203.0.113.123", 9810)
        seed_mapping(_fresh(device), "other", own=9811)
        # The sync page opens the only mapped server, so the status list of the default server offers the Link.
        token = _status_rows(status_list(linker, "device", q=device.name))[device.pk].token

        link(linker, device, [token])

        assert mapping_summary(_fresh(device)) == {
            "default": {"own": 9810},
            "other": {"own": 9811},
            "preferred": "other",
        }

    def test_a_merge_marker_beside_an_oob_id_refuses_the_link(self, linker, server):
        """An OOB link after a merge makes the marker not effective, but a Link would still drop it."""
        winner = make_device("link-merged-oob-winner")
        device = _matched("device", "link-merged-oob", server, "203.0.113.121", 9803)
        seed_mapping(_fresh(device), "default", oob=9804, oob_type="idrac")
        token = page_token(linker, device)
        # The OOB attach refuses a merged donor, so only a hand edit stores a marker beside an OOB ID.
        merged = seed_malformed_entry(Device(), "default", _merged_with_oob(winner, 9804), save=False)
        seed_mapping_row(_fresh(device), merged)
        server.requests.clear()
        before = domain_state()

        proposal = page_link(linker, _fresh(device))
        response = link(linker, device, [token])

        assert (proposal["state"], proposal["token"]) == ("merged", None)
        assert not any("203.0.113.121" in request["path"] for request in server.requests)
        assert domain_state() == before
        assert "assumptions.migrated" in stale_paths(response, device.name)

    @UNREADABLE_ENTRIES
    def test_an_unreadable_entry_refuses_the_link(self, linker, server, entry):
        """A Link would replace the unreadable entry, which the operator must repair first."""
        device = _matched("device", "link-unreadable-entry", server, "203.0.113.122", 9805)
        token = page_token(linker, device)
        seed_malformed_entry(_fresh(device), "default", entry)
        server.requests.clear()
        before = domain_state()

        proposal = page_link(linker, _fresh(device))
        response = link(linker, device, [token])

        assert (proposal["state"], proposal["token"]) == ("refused", None)
        # The page reads a stored controller for its banner; it asks for no match.
        assert {request["path"] for request in server.requests} <= {"/api/v0/devices/9990"}
        assert domain_state() == before
        assert "assumptions.linkable" in stale_paths(response, device.name)

    @UNREADABLE_ENTRIES
    def test_an_unreadable_entry_refuses_the_import_link(self, client, server, entry):
        """The import Link replaces the entry as the page Link does, so it refuses the same entries."""
        from netbox_librenms_plugin.tests.conftest import make_superuser
        from netbox_librenms_plugin.tests.import_server_helpers import librenms_device

        device = seed_malformed_entry(make_device("link-import-unreadable"), "default", entry)
        server.register("/api/v0/devices/9806", {"status": "ok", "devices": [librenms_device(9806, device.name)]})
        for suffix in ("", "/all"):
            server.register(f"/api/v0/inventory/9806{suffix}", {"status": "ok", "inventory": []})
        client.force_login(make_superuser("link-import-unreadable"))
        before = domain_state()

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:device_conflict_action", kwargs={"device_id": 9806}),
            {
                "action": "link",
                "existing_device_id": device.pk,
                "existing_device_type": "device",
                "server_key": "default",
                "use-sysname-toggle": "on",
                "strip-domain-toggle": "off",
            },
            HTTP_HX_REQUEST="true",
        )

        assert response["HX-Reswap"] == "none"
        assert domain_state() == before


# A change grant that admits only objects without a stored mapping: a Link moves its object out of it.
_UNMAPPED_ONLY = unmapped_only_constraint()


def _unmapped_only_writer(client, tag):
    user = make_user_with_perms(f"scope-after-{tag}", [("view", Device)])
    client.force_login(grant(user, "change", Device, constraints=_UNMAPPED_ONLY))
    return client


@pytest.mark.django_db
class TestLinkStaysInTheChangeScope:
    """The saved object must still be in the actor's change scope; else its link rolls back."""

    def test_a_link_that_moves_the_object_out_of_the_scope_is_refused(self, client, server):
        device = _matched("device", "scope-after-single", server, "203.0.113.130", 9900)
        writer = _unmapped_only_writer(client, "single")
        token = page_token(writer, device)
        before = domain_state()

        response = link(writer, device, [token])

        assert domain_state() == before
        assert not any(text.startswith("Linked ") for text in message_texts(response))

    def test_a_refused_row_rolls_back_alone_and_the_other_rows_link(self, client, server):
        first = _matched("device", "scope-after-first", server, "203.0.113.131", 9901)
        second = _matched("device", "scope-after-second", server, "203.0.113.132", 9902)
        writer = _unmapped_only_writer(client, "bulk")
        tokens = [page_token(writer, first), page_token(writer, second)]
        # Only the first row leaves the scope: the grant admits the second by name too.
        from users.models import ObjectPermission

        permission = ObjectPermission.objects.get(
            users__username="scope-after-bulk", actions=["change"], object_types__model="device"
        )
        permission.constraints = [*_UNMAPPED_ONLY, {"name": second.name}]
        permission.save()

        response = link_selected(writer, "device", tokens)

        assert mapping_summary(_fresh(first)) == {}
        assert mapping_summary(_fresh(second)) == {"default": {"own": 9902}}
        texts = message_texts(response)
        assert any(text.startswith(f"'{first.name}': ") for text in texts)
        assert any(text.startswith(f"Linked '{second.name}'") for text in texts)


@pytest.mark.django_db
def test_a_value_error_of_the_row_save_is_no_refusal(linker, server):
    from django.db.models.signals import pre_save

    device = _matched("device", "link-save-error", server, "203.0.113.133", 9903)
    token = page_token(linker, device)
    before = domain_state()

    def fail_save(instance, **_kwargs):
        raise ValueError(f"the save of {instance.name} failed")

    pre_save.connect(fail_save, sender=Device, weak=False)
    try:
        with pytest.raises(ValueError, match="the save of link-save-error failed"):
            link(linker, device, [token])
    finally:
        pre_save.disconnect(fail_save, sender=Device)
    assert domain_state() == before


@transactional_db_with_all_apps()
def test_a_refused_link_sends_no_event(client, server, flushed_events):
    """The savepoint rolls the row back, so the event that its save queued must not be sent either."""
    device = _matched("device", "event-after-single", server, "203.0.113.150", 9980)
    writer = _unmapped_only_writer(client, "event-single")
    token = page_token(writer, device)

    link(writer, device, [token])

    assert mapping_summary(_fresh(device)) == {}
    assert flushed_events == []


@transactional_db_with_all_apps()
def test_a_bulk_link_sends_the_event_of_the_applied_row_only(client, server, flushed_events):
    from users.models import ObjectPermission

    first = _matched("device", "event-after-first", server, "203.0.113.151", 9981)
    second = _matched("device", "event-after-second", server, "203.0.113.152", 9982)
    writer = _unmapped_only_writer(client, "event-bulk")
    tokens = [page_token(writer, first), page_token(writer, second)]
    permission = ObjectPermission.objects.get(
        users__username="scope-after-event-bulk", actions=["change"], object_types__model="device"
    )
    permission.constraints = [*_UNMAPPED_ONLY, {"name": second.name}]
    permission.save()

    link_selected(writer, "device", tokens)

    assert mapping_summary(_fresh(second)) == {"default": {"own": 9982}}
    assert flushed_events == [("device", second.pk)]


@pytest.mark.django_db
class TestSyncPageAnswers:
    def test_a_device_without_a_match_is_not_found(self, linker, server):
        device = make_device("link-no-match")
        give_primary_ip(device, "203.0.113.50/24")

        proposal = page_link(linker, device)

        assert proposal["state"] == "no_match"
        assert proposal["token"] is None

    @pytest.mark.parametrize("editor", [True, False], ids=["writer", "reader"])
    def test_the_no_match_notice_points_to_the_mapping_editor_only_for_its_user(self, client, server, editor):
        device = make_device(f"link-no-match-notice-{editor}")
        give_primary_ip(device, f"203.0.113.{51 + editor}/24")
        client.force_login(make_user_with_perms(f"link-no-match-{editor}", PERMISSIONS if editor else PERMISSIONS[:1]))

        html = sync_page(client, device).content.decode()

        assert ("data-no-match-edit-mapping" in html) is editor
        assert ("data-no-match-ask-for-mapping-edit" in html) is (not editor)

    @pytest.mark.parametrize(("ipv6_id", "state"), [(8701, "conflict"), (None, "no_match")], ids=["disagree", "none"])
    def test_add_is_offered_only_when_no_probe_matched(self, linker, server, ipv6_id, state):
        device = make_device(f"link-dual-{state}")
        give_primary_ip(device, "198.51.100.80/24")
        give_primary_ip(_fresh(device), "2001:db8::80/64")
        if ipv6_id is not None:
            register_match(server, "198.51.100.80", 8700, hostname=device.name)
            register_match(server, quote("2001:db8::80", safe=""), ipv6_id, hostname=f"{device.name}-v6")

        page = sync_page(linker, device)
        rows = _status_rows(status_list(linker, "device", q=device.name))

        offered = state == "no_match"
        assert (page.context["link"]["state"], page.context["link"]["token"]) == (state, None)
        assert page.context["show_add_device"] is offered
        assert (page.context["v1v2form"] is not None, page.context["v3form"] is not None) == (offered, offered)
        assert rows[device.pk].state == state
        assert mapping_summary(_fresh(device)) == {}
        if not offered:
            assert page.context["link"]["conflict_ids"] == (8700, 8701)
            assert 'data-link-branch="conflict"' in page.content.decode()

    @pytest.mark.parametrize("answer", ["server_error", "disconnect"])
    def test_an_unreachable_server_is_not_reported_as_not_found(self, linker, server, answer):
        device = make_device("link-unreachable")
        give_primary_ip(device, "203.0.113.60/24")
        if answer == "server_error":
            server.register("/api/v0/devices/203.0.113.60", {"status": "error"}, status=500)
        else:
            server.register_disconnect("/api/v0/devices/203.0.113.60")

        proposal = page_link(linker, device)

        assert proposal["state"] == "unreachable"
        # An unanswered primary IP probe makes a later name match untrustworthy, so the name is not asked.
        assert [request["path"] for request in server.requests] == ["/api/v0/devices/203.0.113.60"]

    @KINDS
    def test_a_match_of_the_own_oob_controller_is_refused_and_offers_no_link(self, linker, server, kind):
        obj = _matched(kind, f"link-own-oob-{kind}", server, "203.0.113.141", 9960)
        seed_mapping(_fresh(obj), "default", oob=9960, oob_type="idrac")
        refusal = REFUSALS[Reason.OWN_CONTROLLER_ID]

        page = sync_page(linker, obj)

        proposal = page.context["link"]
        assert (proposal["state"], proposal["token"], proposal["refusal"]) == ("not_host", None, refusal)
        assert rendered_link_form(linker, obj) is None
        assert refusal in unescape(page.content.decode())
        if kind == "device":
            row = _status_rows(status_list(linker, "device", q=obj.name))[obj.pk]
            assert (row.state, row.token, row.refusal) == ("not_host", None, refusal)
        assert mapping_summary(_fresh(obj)) == {"default": {"oob": 9960, "oob_type": "idrac"}}

    @KINDS
    def test_the_name_match_is_offered_when_the_primary_ip_finds_the_own_oob_controller(self, linker, server, kind):
        obj = _matched(kind, f"link-oob-then-name-{kind}", server, "203.0.113.143", 9966)
        seed_mapping(_fresh(obj), "default", oob=9966, oob_type="idrac")
        register_match(server, obj.name, 9967, hostname=obj.name)

        proposal = page_link(linker, obj)
        if kind == "device":
            row = _status_rows(status_list(linker, "device", q=obj.name))[obj.pk]
            assert (row.state, row.librenms_id, row.matched_by) == ("match", 9967, "name")
            assert row.token
        response = link(linker, obj, [proposal["token"]])

        assert (proposal["state"], proposal["librenms_id"], proposal["matched_by"]) == ("match", 9967, "name")
        assert response.status_code == 302
        assert mapping_summary(_fresh(obj)) == {"default": {"own": 9967, "oob": 9966, "oob_type": "idrac"}}

    @KINDS
    def test_a_status_row_opens_the_sync_page_on_the_server_that_the_list_checked(self, linker, server, kind):
        """The object prefers the other server, so a sync page link without the checked server opens that one."""
        from urllib.parse import parse_qs, urlsplit

        from netbox_librenms_plugin.tests._html_helpers import open_tags

        obj = _matched(kind, f"status-checked-server-{kind}", server, "203.0.113.144", 9968)
        seed_mapping(_fresh(obj), "default", oob=9968, oob_type="idrac")
        seed_mapping(_fresh(obj), "other", own=9969, preferred=True)

        response = status_list(linker, kind, q=obj.name)

        assert _status_rows(response)[obj.pk].state == "not_host"
        name = "device_librenms_sync" if kind == "device" else "vm_librenms_sync"
        sync_path = reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs={"pk": obj.pk})
        links = [urlsplit(tag["href"]) for tag in open_tags(response.content.decode(), "a") if tag.get("href")]
        links = [link for link in links if link.path == sync_path]
        assert links
        assert all(parse_qs(link.query) == {"server_key": ["default"]} for link in links)

    @KINDS
    def test_a_status_row_of_an_unmapped_object_opens_the_link_proposal(self, linker, server, kind):
        """The row link names the checked server, and an object without a mapping opens the page on it."""
        from urllib.parse import urlsplit

        from netbox_librenms_plugin.tests._html_helpers import open_tags

        obj = _matched(kind, f"status-unmapped-{kind}", server, "203.0.113.145", 9970)

        response = status_list(linker, kind, q=obj.name)

        assert _status_rows(response)[obj.pk].state == "match"
        name = "device_librenms_sync" if kind == "device" else "vm_librenms_sync"
        sync_path = reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs={"pk": obj.pk})
        links = [urlsplit(tag["href"]) for tag in open_tags(response.content.decode(), "a") if tag.get("href")]
        links = [href for href in links if href.path == sync_path]
        assert links
        for href in links:
            page = linker.get(f"{href.path}?{href.query}")
            assert page.status_code == 200
            proposal = page.context["link"]
            assert (proposal["state"], proposal["server_key"], proposal["librenms_id"]) == ("match", "default", 9970)
            assert proposal["token"]

    def test_a_refused_stored_value_asks_for_repair_and_makes_no_lookup(self, linker, server):
        from netbox_librenms_plugin.tests.mapping_fixtures import seed_quarantined

        device = _matched("device", "link-refused", server, "203.0.113.140", 9950)
        seed_quarantined(_fresh(device))

        page = sync_page(linker, device)
        listed = status_list(linker, "device", q=device.name)

        body = page.content.decode()
        assert page.context["link"]["state"] == "refused"
        assert page.context["show_add_device"] is False
        # The card and the guidance each take the repair branch; neither takes the branch of a lookup without a match.
        assert body.count('data-link-branch="refused"') == 2
        assert 'data-link-branch="no_match"' not in body
        assert [record.librenms_status for record in listed.context["table"].data.data] == ["refused"]
        assert server.requests == []

    @UNREADABLE_ENTRIES
    def test_an_unreadable_entry_asks_for_repair_and_proposes_no_match(self, linker, server, entry):
        device = _matched("device", "link-unreadable-page", server, "203.0.113.143", 9954)
        seed_malformed_entry(_fresh(device), "default", entry)
        server.requests.clear()

        page = sync_page(linker, _fresh(device))
        listed = status_list(linker, "device", q=device.name)

        body = page.content.decode()
        assert (page.context["link"]["state"], page.context["link"]["token"]) == ("refused", None)
        assert page.context["show_add_device"] is False
        assert body.count('data-link-branch="refused"') == 2
        assert [record.librenms_status for record in listed.context["table"].data.data] == ["refused"]
        # The page reads a stored controller for its banner; it asks for no match.
        assert {request["path"] for request in server.requests} <= {"/api/v0/devices/9990"}

    def test_a_merged_donor_with_an_oob_link_is_merged_and_makes_no_lookup(self, linker, server):
        """The marker beside a live OOB link is no unreadable value, so the page does not ask for a repair."""
        winner = make_device("winner-of-the-merged-page")
        device = _matched("device", "link-merged-page", server, "203.0.113.141", 9951)
        seed_malformed_entry(_fresh(device), "default", _merged_with_oob(winner, 9952))
        server.requests.clear()

        page = sync_page(linker, _fresh(device))
        listed = status_list(linker, "device", q=device.name)

        body = page.content.decode()
        assert (page.context["link"]["state"], page.context["link"]["token"]) == ("merged", None)
        assert page.context["show_add_device"] is False
        assert body.count('data-link-branch="merged"') == 2
        assert 'data-link-branch="refused"' not in body
        assert [record.librenms_status for record in listed.context["table"].data.data] == ["merged"]
        assert server.requests == []
        assert mapping_summary(_fresh(device))["default"]["oob"] == 9952

    def test_a_merged_donor_builds_no_add_form_and_asks_librenms_nothing(self, linker, server):
        winner = make_device("winner-of-the-merged-add")
        device = _matched("device", "link-merged-add", server, "203.0.113.144", 9955)
        seed_mapping(_fresh(device), "default", migrated_to=winner.pk)
        server.requests.clear()

        page = sync_page(linker, _fresh(device))

        body = page.content.decode()
        assert page.context["show_add_device"] is False
        assert (page.context["v1v2form"], page.context["v3form"]) == (None, None)
        assert 'id="add-device-modal"' not in body
        assert 'data-bs-target="#add-device-modal"' not in body
        assert server.requests == []

    def test_an_unnamed_owner_of_the_match_is_not_named(self, linker, server):
        device = _matched("device", "link-unnamed-owner", server, "203.0.113.142", 9953)
        seed_mapping(make_device("link-unnamed-owner-holder"), "default", own=9953)
        Device.objects.filter(name="link-unnamed-owner-holder").update(name=None)

        proposal = page_link(linker, device)
        rows = _status_rows(status_list(linker, "device", q=device.name))

        assert (proposal["state"], proposal["owner_label"]) == ("owned", None)
        assert (rows[device.pk].state, rows[device.pk].owner_label) == ("owned", None)

    @pytest.mark.parametrize("can_link", [True, False], ids=["writer", "reader"])
    def test_the_not_linked_notice_tells_only_a_writer_to_click_link(self, client, server, can_link):
        device = _matched("device", f"link-notice-{can_link}", server, f"203.0.113.{71 + can_link}", 8710 + can_link)
        client.force_login(
            make_user_with_perms(f"link-notice-{can_link}", PERMISSIONS if can_link else PERMISSIONS[:1])
        )

        html = sync_page(client, device).content.decode()

        assert ("data-link-instruction" in html) is can_link
        assert ("data-link-ask" in html) is (not can_link)

    def test_a_viewer_without_change_permission_sees_the_match_without_a_token(self, client, server):
        device = _matched("device", "link-read-only", server, "203.0.113.70", 8700)
        client.force_login(make_user_with_perms("link-reader", [("view", Device)]))

        proposal = page_link(client, device)

        assert proposal["state"] == "match"
        assert proposal["token"] is None


@pytest.mark.django_db
class TestReadersNeedAStoredLink:
    """A refresh or a device-field sync reads the stored link only; it never matches, writes or fetches."""

    @pytest.mark.parametrize(
        "route",
        ["device_interface_sync", "device_ipaddress_sync", "device_vlan_sync", "device_module_sync"],
    )
    def test_a_refresh_of_an_unlinked_device_fetches_nothing(self, linker, server, route):
        device = _matched("device", f"link-refresh-{route}", server, "203.0.113.80", 8800)
        before = domain_state()

        response = linker.post(
            reverse(f"plugins:netbox_librenms_plugin:{route}", args=[device.pk]),
            {"server_key": "default"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert domain_state() == before
        assert server.requests == []
        assert "Not linked to Default LibreNMS." in message_texts(response)

    @pytest.mark.parametrize("route", ["update_device_name", "update_device_serial", "update_device_type"])
    def test_a_device_field_sync_of_an_unlinked_device_refuses(self, linker, server, route):
        device = _matched("device", f"link-field-{route}", server, "203.0.113.90", 8900)
        before = domain_state()

        response = linker.post(
            reverse(f"plugins:netbox_librenms_plugin:{route}", args=[device.pk]), {"server_key": "default"}
        )

        assert response.status_code == 302
        assert domain_state() == before
        assert server.requests == []
        assert message_texts(response) == ["Not linked to Default LibreNMS."]


def _status_rows(response):
    return response.context["table"].link_rows


@pytest.mark.django_db
class TestStatusLists:
    def test_each_row_shows_its_stored_link_or_its_match(self, linker, server):
        from dcim.models import DeviceRole

        role = DeviceRole.objects.create(name="link-status", slug="link-status", color="00ff00")
        devices = {}
        for name, address, librenms_id in [
            ("status-a-linked", "198.18.1.1", 9005),
            ("status-b-match", "198.18.1.2", 9002),
            ("status-c-owned", "198.18.1.3", 9003),
            ("status-d-twin", "198.18.1.4", 9004),
            ("status-e-twin", "198.18.1.5", 9004),
            ("status-f-none", "198.18.1.6", None),
        ]:
            device = make_device(name)
            device.role = role
            device.save()
            if address:
                give_primary_ip(device, f"{address}/24")
            if librenms_id:
                register_match(server, address, librenms_id, hostname=name)
            devices[name] = device
        seed_mapping(devices["status-a-linked"], "default", own=9001)
        seed_mapping(make_device("status-owner"), "default", own=9003)
        before = domain_state()

        response = status_list(linker, "device", role=role.pk)

        assert domain_state() == before
        rows = _status_rows(response)
        states = {device.name: rows[device.pk].state for device in devices.values() if device.pk in rows}
        assert states == {
            "status-b-match": "match",
            "status-c-owned": "owned",
            "status-d-twin": "ambiguous",
            "status-e-twin": "ambiguous",
            "status-f-none": "no_match",
        }
        assert [pk for pk, row in rows.items() if row.token] == [devices["status-b-match"].pk]
        listed = {record.pk: record.librenms_status for record in response.context["table"].data.data}
        assert listed[devices["status-a-linked"].pk] == "linked"
        # The linked row is never matched: no lookup by its address or name, and no read of its stored ID.
        linked_lookups = ("198.18.1.1", "status-a-linked", "/9001")
        assert not [request["path"] for request in server.requests if request["path"].endswith(linked_lookups)]

    def test_matching_stops_at_the_deadline_and_reports_the_rows_not_checked(self, linker, server, monkeypatch):
        import json
        import time

        from netbox_librenms_plugin.views import status_check

        monkeypatch.setattr(status_check, "STATUS_MATCH_DEADLINE_SECONDS", 1)
        cluster = make_cluster("link-deadline")
        vms = [_object("virtualmachine", f"deadline-{index}", cluster=cluster) for index in range(3)]
        for index, vm in enumerate(vms):
            give_primary_ip(vm, f"198.18.2.{index + 1}/24")
        body = json.dumps({"status": "ok", "devices": [{"device_id": 9100, "hostname": "deadline-0"}]}).encode()
        # The first answer arrives in parts, each inside a socket timeout, over almost five seconds.
        parts = [body[index : index + 10] for index in range(0, len(body), 10)]
        server.register_streamed("/api/v0/devices/198.18.2.1", parts, pause=0.8, headers={"Connection": "keep-alive"})
        before = domain_state()
        started = time.perf_counter()

        response = status_list(linker, "virtualmachine", cluster=cluster.pk)

        assert time.perf_counter() - started < 3
        assert domain_state() == before
        rows = _status_rows(response)
        assert [rows[vm.pk].state for vm in vms] == ["not_checked", "not_checked", "not_checked"]
        assert [request["path"] for request in server.requests] == ["/api/v0/devices/198.18.2.1"]
        assert any(text.startswith("3 of 3 unlinked objects") for text in message_texts(response))

    def test_a_row_that_htmx_pages_in_links_through_the_forms_of_a_first_page_without_offers(self, linker, server):
        """NetBox swaps a later page in as a table fragment, so its Link controls use the forms of the first page."""
        import re

        from dcim.models import DeviceRole

        role = DeviceRole.objects.create(name="htmx-pages", slug="htmx-pages", color="00ff00")
        # NetBox folds up to five orphans into the last page, so page one holds one linked row of seven.
        linked = [make_device(f"htmx-pages-a{index}") for index in range(6)]
        unlinked = make_device("htmx-pages-b")
        for device in (*linked, unlinked):
            device.role = role
            device.save()
        for index, device in enumerate(linked):
            seed_mapping(device, "default", own=9970 + index)
        give_primary_ip(unlinked, "198.18.9.2/24")
        register_match(server, "198.18.9.2", 9962)
        list_url = reverse("plugins:netbox_librenms_plugin:device_status_list")

        first = status_list(linker, "device", role=role.pk, per_page=1)
        fragment = linker.get(list_url, {"role": role.pk, "per_page": 1, "page": 2}, HTTP_HX_REQUEST="true")
        tokens = re.findall(
            r'form="librenms-link-row" name="confirmation_intent" value="([^"]+)"', fragment.content.decode()
        )
        second_page = f"{list_url}?role={role.pk}&per_page=1&page=2"
        response = linker.post(
            reverse("plugins:netbox_librenms_plugin:link_selected", kwargs={"object_type": "device"}),
            {"server_key": "default", FIELD: tokens},
            HTTP_REFERER=f"http://testserver{second_page}",
        )

        assert not any(row.token for row in _status_rows(first).values())
        for form in ("librenms-link-row", "librenms-link-selected"):
            assert f'id="{form}"' in first.content.decode()
        assert len(tokens) == 1
        assert response.url == second_page
        assert mapping_summary(_fresh(unlinked)) == {"default": {"own": 9962}}

    def test_a_quick_search_row_links_through_the_forms_of_the_unfiltered_first_page(self, linker, server):
        """NetBox quick search swaps its result in as a table fragment, so its Link uses the forms of the empty list."""
        import re

        unlinked = _matched("device", "quick-search-b", server, "198.18.9.3", 9963)
        list_url = reverse("plugins:netbox_librenms_plugin:device_status_list")

        first = linker.get(list_url)
        fragment = linker.get(list_url, {"q": "quick-search-b"}, HTTP_HX_REQUEST="true")
        tokens = re.findall(
            r'form="librenms-link-row" name="confirmation_intent" value="([^"]+)"', fragment.content.decode()
        )
        response = linker.post(
            reverse("plugins:netbox_librenms_plugin:link_selected", kwargs={"object_type": "device"}),
            {"server_key": "default", FIELD: tokens},
            HTTP_REFERER=f"http://testserver{list_url}?q=quick-search-b",
        )

        for form in ("librenms-link-row", "librenms-link-selected"):
            assert f'id="{form}"' in first.content.decode()
        assert len(tokens) == 1
        assert response.status_code == 302
        assert mapping_summary(_fresh(unlinked)) == {"default": {"own": 9963}}

    def test_the_unfiltered_list_renders_without_link_forms_when_no_server_is_usable(self, linker, settings):
        configure_librenms_servers(settings, {})

        response = linker.get(reverse("plugins:netbox_librenms_plugin:device_status_list"))

        assert response.status_code == 200
        assert 'id="librenms-link-selected"' not in response.content.decode()

    def test_an_unreachable_server_is_not_checked_rather_than_not_found(self, linker, server):
        cluster = make_cluster("link-unreachable-list")
        vm = _object("virtualmachine", "unreachable-vm", cluster=cluster)
        give_primary_ip(vm, "198.18.3.1/24")
        server.register("/api/v0/devices/198.18.3.1", {"status": "error"}, status=503)

        response = status_list(linker, "virtualmachine", cluster=cluster.pk)

        assert _status_rows(response)[vm.pk].state == "unreachable"
        assert any(text.startswith("1 of 1 unlinked objects") for text in message_texts(response))

    def test_a_row_whose_custom_fields_are_not_an_object_asks_for_repair_and_the_list_renders(self, linker, server):
        linked = seed_mapping(make_device("status-malformed-a-linked"), "default", own=9981)
        malformed = _matched("device", "status-malformed-b", server, "198.18.4.2", 9982)
        Device.objects.filter(pk=malformed.pk).update(custom_field_data=[])
        server.requests.clear()

        response = status_list(linker, "device", q="status-malformed")

        listed = {record.pk: record.librenms_status for record in response.context["table"].data.data}
        assert listed == {linked.pk: "linked", malformed.pk: "refused"}
        assert 'data-link-state="refused"' in response.content.decode()
        assert server.requests == []

    def test_a_chassis_member_whose_custom_fields_are_not_an_object_asks_for_repair_on_every_member(
        self, linker, server
    ):
        master, member = _chassis_master("status-malformed-member", server, "198.18.4.3", 9983)
        Device.objects.filter(pk=member.pk).update(custom_field_data=[])
        server.requests.clear()

        response = status_list(linker, "device", q=master.name)
        pages = [sync_page(linker, _fresh(device)) for device in (master, member)]

        assert [record.pk for record in response.context["table"].data.data] == [master.pk]
        # The list cannot decide the owner of the chassis, so each of its rows says that the owner is unknown.
        assert "data-owner-unknown" in response.content.decode()
        assert _status_rows(response) == {}
        assert [page.context["chassis_owner_problem"]["problem"] for page in pages] == ["malformed", "malformed"]
        assert 'id="librenms-move-to-master"' not in pages[0].content.decode()
        assert server.requests == []

    @KINDS
    def test_the_repair_link_of_a_row_whose_custom_fields_are_not_an_object_shows_the_refusal(
        self, linker, server, kind
    ):
        import re

        from netbox_librenms_plugin.server_selection import MALFORMED_MAPPING_MESSAGE

        malformed = _matched(kind, f"status-repair-link-{kind}", server, "198.18.4.4", 9984)
        type(malformed).objects.filter(pk=malformed.pk).update(custom_field_data=[])
        server.requests.clear()
        listed = status_list(linker, kind, q=malformed.name).content.decode()
        href = re.search(r'<a href="([^"]+)" data-link-state="refused"', listed).group(1)

        page = linker.get(unescape(href))

        assert page.status_code == 200
        assert page.context["server_selection_state"] == "malformed_mapping"
        assert MALFORMED_MAPPING_MESSAGE in unescape(page.content.decode())
        assert 'id="librenms-server-selection-recovery"' not in page.content.decode()
        assert server.requests == []


def _model_as_controller(device, slug="idrac-platform"):
    """Give *device* a platform that marks it as a controller."""
    from dcim.models import Platform

    device.platform = Platform.objects.create(name=f"iDRAC {slug}", slug=slug)
    device.save()


@pytest.mark.django_db
class TestLinkFacts:
    """Link decides the identity again from the facts of the offer, on the current NetBox object."""

    def test_a_controller_match_is_stale_when_the_device_is_no_controller_any_more(self, linker, server):
        device = _object("device", "facts-controller")
        _model_as_controller(device)
        give_primary_ip(device, "198.18.12.1/24")
        register_match(server, "198.18.12.1", 9801, hostname=device.name, os="drac")
        token = page_token(linker, device)
        Device.objects.filter(pk=device.pk).update(platform=None)

        response = link(linker, _fresh(device), [token])

        assert mapping_summary(_fresh(device)) == {}
        assert stale_paths(response, device.name) == {"assumptions.refusal"}

    def test_a_refused_second_address_that_becomes_a_host_makes_the_link_stale(self, linker, server):
        """The controller on one address contradicts nothing, until the device itself is a controller."""
        device = _object("device", "facts-refused")
        give_primary_ip(device, "198.18.12.2/24")
        give_primary_ip(_fresh(device), "2001:db8:12::2/64")
        register_match(server, "198.18.12.2", 9802, hostname="facts-refused-bmc", os="drac")
        register_match(server, "2001%3Adb8%3A12%3A%3A2", 9803, hostname=device.name)
        token = page_token(linker, device)
        _model_as_controller(_fresh(device), slug="idrac-refused")

        response = link(linker, _fresh(device), [token])

        assert mapping_summary(_fresh(device)) == {}
        assert stale_paths(response, device.name) == {"assumptions.refused"}
        assert page_link(linker, _fresh(device))["state"] == "conflict"

    def test_a_match_beside_a_refused_controller_links(self, linker, server):
        device = _object("device", "facts-unchanged")
        give_primary_ip(device, "198.18.12.3/24")
        give_primary_ip(_fresh(device), "2001:db8:12::3/64")
        register_match(server, "198.18.12.3", 9804, hostname="facts-unchanged-bmc", os="drac")
        register_match(server, "2001%3Adb8%3A12%3A%3A3", 9805, hostname=device.name)

        link(linker, device, [page_token(linker, device)])

        assert mapping_summary(_fresh(device)) == {"default": {"own": 9805}}


@pytest.mark.django_db
def test_a_selected_master_with_an_unreadable_member_is_stale_and_the_other_row_links(linker, server):
    master, member = _chassis_master("bulk-unreadable", server, "198.18.12.4", 9806)
    other = _matched("device", "bulk-unreadable-other", server, "198.18.12.5", 9807)
    tokens = [page_token(linker, obj) for obj in (master, other)]
    Device.objects.filter(pk=member.pk).update(custom_field_data=[])

    response = link_selected(linker, "device", tokens)

    assert mapping_summary(_fresh(master)) == {}
    assert "assumptions.refusal" in stale_paths(response, master.name)
    assert mapping_summary(_fresh(other)) == {"default": {"own": 9807}}


@pytest.mark.django_db
@KINDS
def test_a_selected_object_with_unreadable_custom_fields_is_stale_and_the_other_row_links(linker, server, kind):
    cluster = make_cluster(f"unreadable-{kind}")
    broken = _matched(kind, f"unreadable-{kind}", server, "198.18.12.6", 9808, cluster=cluster)
    other = _matched(kind, f"unreadable-other-{kind}", server, "198.18.12.7", 9809, cluster=cluster)
    tokens = [page_token(linker, obj) for obj in (broken, other)]
    type(broken).objects.filter(pk=broken.pk).update(custom_field_data=[])

    response = link_selected(linker, kind, tokens)

    assert "assumptions.linkable" in stale_paths(response, broken.name)
    assert mapping_summary(_fresh(other)) == {"default": {"own": 9809}}


@pytest.mark.django_db
def test_a_marker_beside_a_stored_host_id_is_a_refused_link_and_no_missing_device(linker, server):
    winner = make_device("winner-beside-an-own-id")
    device = make_device("marker-beside-an-own-id")
    marker = _merged_with_oob(winner, 9811)["_migrated_to"]
    seed_malformed_entry(device, "default", {"id": 9810, "_migrated_to": marker})

    page = sync_page(linker, _fresh(device))

    body = page.content.decode()
    assert 'data-identity-refusal="merged"' in body
    assert page.context["host_not_read"] is True
    assert "data-device-not-found" not in body
    assert page.context["show_add_device"] is False
    assert server.requests == []


@pytest.mark.django_db
def test_the_status_list_shows_a_merged_donor_that_kept_its_host_id_as_merged(linker, server):
    """Only a hand edit stores this entry; the sync page refuses it as merged, so the list must not say linked."""
    winner = make_device("status-kept-id-winner")
    device = make_device("status-kept-id-donor")
    marker = _merged_with_oob(winner, 9813)["_migrated_to"]
    seed_malformed_entry(device, "default", {"id": 9812, "_migrated_to": marker})

    response = status_list(linker, "device", q=device.name)

    listed = {record.pk: record.librenms_status for record in response.context["table"].data.data}
    assert listed == {device.pk: "merged"}
    assert server.requests == []


@pytest.mark.django_db
@KINDS
def test_the_status_list_shows_a_host_id_that_is_the_oob_id_as_a_mapping_to_repair(linker, server, kind):
    """Older code stored the controller ID in both slots; that ID is no host link."""
    obj = _matched(kind, f"status-own-is-oob-{kind}", server, "203.0.113.142", 9961)
    seed_malformed_entry(_fresh(obj), "default", {"id": 9961, "oob": {"id": 9961, "type": "idrac"}})

    response = status_list(linker, kind, q=obj.name)

    listed = {record.pk: record.librenms_status for record in response.context["table"].data.data}
    assert listed == {obj.pk: "refused"}
    assert server.requests == []


@pytest.mark.django_db
@KINDS
@pytest.mark.parametrize("lost", [("view",), ("view", "change")], ids=["view", "view-and-change"])
def test_a_link_whose_object_left_the_view_scope_names_it_only_to_a_writer_who_may_change_it(
    client, server, kind, lost
):
    """The outcome line names the object, and a change grant lets the writer see it ("may see" is view or change)."""
    from users.models import ObjectPermission

    obj = _matched(kind, f"unviewed-{kind}-{len(lost)}", server, "198.18.7.1", 9500)
    user = make_user_with_perms(f"unviewed-writer-{kind}-{len(lost)}", PERMISSIONS)
    client.force_login(user)
    token = page_token(client, obj)
    ObjectPermission.objects.filter(users=user, actions__overlap=list(lost), object_types__model=kind).delete()
    client.force_login(user)
    before = domain_state()

    response = link(client, obj, [token])

    changeable = "change" not in lost
    assert mapping_summary(_fresh(obj)) == ({"default": {"own": 9500}} if changeable else {})
    assert (domain_state() == before) is not changeable
    assert message_texts(response)
    assert any(obj.name in text for text in message_texts(response)) is changeable


@pytest.mark.django_db
@KINDS
class TestLinkSelected:
    def test_two_tokens_for_one_id_both_refuse_and_an_unrelated_row_applies(self, linker, server, kind):
        cluster = make_cluster(f"bulk-{kind}")
        first = _matched(kind, f"bulk-first-{kind}", server, "198.18.4.1", 9200, cluster=cluster)
        second = _matched(kind, f"bulk-second-{kind}", server, "198.18.4.2", 9200, cluster=cluster)
        third = _matched(kind, f"bulk-third-{kind}", server, "198.18.4.3", 9201, cluster=cluster)
        # Each sync page sees only its own match, so it offers each one a token for the same ID.
        tokens = [page_token(linker, obj) for obj in (first, second, third)]

        response = link_selected(linker, kind, tokens)

        assert response.status_code == 302
        assert mapping_summary(_fresh(first)) == {}
        assert mapping_summary(_fresh(second)) == {}
        assert mapping_summary(_fresh(third)) == {"default": {"own": 9201}}
        assert "claims.shared" in stale_paths(response, first.name)
        assert "claims.shared" in stale_paths(response, second.name)
        assert f"Linked '{third.name}' to LibreNMS ID 9201 on Default LibreNMS." in message_texts(response)

    def test_the_own_oob_controller_id_refuses_its_row_and_the_other_row_links(self, linker, server, kind):
        cluster = make_cluster(f"own-oob-{kind}")
        alone = _matched(kind, f"own-oob-alone-{kind}", server, "198.18.7.1", 9500, cluster=cluster)
        first = _matched(kind, f"own-oob-first-{kind}", server, "198.18.7.2", 9501, cluster=cluster)
        second = _matched(kind, f"own-oob-second-{kind}", server, "198.18.7.3", 9502, cluster=cluster)
        tokens = [page_token(linker, obj) for obj in (alone, first, second)]
        # The OOB link arrives after the offer, so the identity rule now refuses the ID.
        for obj, oob in ((alone, 9500), (first, 9501)):
            seed_mapping(_fresh(obj), "default", oob=oob, oob_type="idrac")

        single = link(linker, alone, tokens[:1])
        bulk = link_selected(linker, kind, tokens[1:])

        assert (single.status_code, bulk.status_code) == (302, 302)
        for response, obj, oob in ((single, alone, 9500), (bulk, first, 9501)):
            assert "assumptions.refusal" in stale_paths(response, obj.name)
            assert mapping_summary(_fresh(obj)) == {"default": {"oob": oob, "oob_type": "idrac"}}
        assert f"Linked '{second.name}' to LibreNMS ID 9502 on Default LibreNMS." in message_texts(bulk)
        assert mapping_summary(_fresh(second)) == {"default": {"own": 9502}}

    def test_a_token_whose_object_left_the_change_scope_refuses(self, client, server, kind):
        from users.models import ObjectPermission

        first = _matched(kind, f"scope-first-{kind}", server, "198.18.5.1", 9300)
        second = _matched(kind, f"scope-second-{kind}", server, "198.18.5.2", 9301)
        user = make_user_with_perms(f"scope-writer-{kind}", PERMISSIONS)
        client.force_login(user)
        tokens = [page_token(client, first), page_token(client, second)]
        ObjectPermission.objects.filter(users=user, actions=["change"], object_types__model=kind).delete()
        model = type(first)
        client.force_login(grant(user, "change", model, constraints={"pk": second.pk}))

        response = link_selected(client, kind, tokens)

        assert mapping_summary(_fresh(first)) == {}
        assert mapping_summary(_fresh(second)) == {"default": {"own": 9301}}
        assert "context.subject" in stale_paths(response, first.name)

    def test_the_status_list_offers_the_tokens_that_link_selected_applies(self, linker, server, kind):
        cluster = make_cluster(f"offered-{kind}")
        objects = []
        for index in range(2):
            obj = _object(kind, f"offered-{kind}-{index}", cluster=cluster)
            give_primary_ip(obj, f"198.18.6.{index + 1}/24")
            register_match(server, f"198.18.6.{index + 1}", 9400 + index)
            objects.append(obj)
        filters = {"cluster": cluster.pk} if kind == "virtualmachine" else {"q": f"offered-{kind}"}

        rows = _status_rows(status_list(linker, kind, **filters))
        response = link_selected(linker, kind, [rows[obj.pk].token for obj in objects])

        assert response.status_code == 302
        assert [mapping_summary(_fresh(obj)) for obj in objects] == [
            {"default": {"own": 9400}},
            {"default": {"own": 9401}},
        ]


@pytest.mark.django_db
def test_a_token_of_another_model_refuses_on_the_route_of_a_list(linker, server):
    vm = _matched("virtualmachine", "substituted-vm", server, "198.18.7.1", 9500)
    device = _matched("device", "substituted-device", server, "198.18.7.2", 9501)
    before = domain_state()

    response = link_selected(linker, "device", [page_token(linker, vm)])

    assert domain_state() == before
    assert "context.subject" in stale_paths(response, vm.name)
    assert device.name not in " ".join(message_texts(response))


@transactional_db_with_all_apps()
def test_two_links_of_one_id_never_make_two_owners(server):
    first = _matched("device", "race-first", server, "198.18.8.1", 9600)
    second = _matched("device", "race-second", server, "198.18.8.2", 9600)
    user = make_user_with_perms("race-writer", PERMISSIONS)
    clients = []
    tokens = []
    for obj in (first, second):
        client = Client()
        client.force_login(user)
        clients.append(client)
        tokens.append(page_token(client, obj))

    responses, claim_keys = run_librenms_id_claim_race(
        *(
            (lambda client=client, obj=obj, token=token: link(client, obj, [token]))
            for client, obj, token in zip(clients, (first, second), tokens, strict=True)
        )
    )

    assert len(set(claim_keys)) == 1
    owners = [obj for obj in (first, second) if mapping_summary(_fresh(obj)) == {"default": {"own": 9600}}]
    assert len(owners) == 1
    loser = (first, second)[1 - (first, second).index(owners[0])]
    assert mapping_summary(_fresh(loser)) == {}
    loser_texts = message_texts(responses[(first, second).index(loser)])
    assert "assumptions.refusal" in stale_paths(responses[(first, second).index(loser)], loser.name) or (
        TRY_AGAIN_MESSAGE in loser_texts
    )


def _chassis_master(tag, server, address, librenms_id):
    """Return the master of a new two-member chassis, which matches *librenms_id*, and the other member."""
    master, member = make_device(f"{tag}-master"), make_device(f"{tag}-member")
    chassis = make_virtual_chassis(f"{tag}-vc", master, member)
    chassis.master = master
    chassis.save()
    master = _fresh(master)
    give_primary_ip(master, f"{address}/24")
    register_match(server, address, librenms_id, hostname=master.name)
    return master, _fresh(member)


@pytest.mark.django_db
class TestLinkOfAChassisMember:
    def test_the_chassis_master_links(self, linker, server):
        master, _member = _chassis_master("vc-link", server, "198.18.10.1", 9700)

        link(linker, master, [page_token(linker, master)])

        assert mapping_summary(_fresh(master)) == {"default": {"own": 9700}}

    @pytest.mark.parametrize("page", ["master", "member"])
    def test_the_rendered_link_form_of_a_chassis_page_writes_to_the_master(self, linker, server, page):
        master, member = _chassis_master(f"vc-{page}-page", server, "198.18.10.12", 9701)

        form = rendered_link_form(linker, master if page == "master" else member)
        assert form is not None, "the page renders no Link form"
        action, fields = form
        response = linker.post(action, fields)

        assert response.status_code == 302
        assert action == lifecycle_url(master)
        assert mapping_summary(_fresh(master)) == {"default": {"own": 9701}}
        assert mapping_summary(_fresh(member)) == {}

    def test_the_link_of_each_chassis_page_names_the_master_as_its_target(self, linker, server):
        master, member = _chassis_master("vc-link-target", server, "198.18.10.21", 9709)

        assert page_link(linker, _fresh(master))["target"] == "this object"
        assert page_link(linker, _fresh(member))["target"] == f"the chassis master '{master.name}'"

    def test_the_link_of_a_member_page_names_no_unnamed_master(self, linker, server):
        master, member = _chassis_master("vc-link-unnamed", server, "198.18.10.22", 9710)
        Device.objects.filter(pk=master.pk).update(name=None)

        proposal = page_link(linker, _fresh(member))

        assert (proposal["state"], proposal["target"]) == ("match", "the chassis master")

    def test_a_member_page_shows_the_link_form_and_the_field_refusal(self, linker, server):
        """The member page offers the master's Link and still says why it syncs no field of the member."""
        _master, member = _chassis_master("vc-link-refusal", server, "198.18.10.19", 9707)

        html = sync_page(linker, _fresh(member)).content.decode()

        assert rendered_link_form(linker, _fresh(member)) is not None
        assert "data-chassis-member-refusal" in html

    def test_a_member_page_links_the_master_for_a_writer_who_may_only_change_the_master(self, client, server):
        """A change grant on the master lets the writer see it ("may see" is view or change)."""
        master, member = _chassis_master("vc-link-change-only", server, "198.18.10.29", 9729)
        user = grant(make_user_with_perms("vc-link-change-only", []), "view", Device, constraints={"pk": member.pk})
        client.force_login(grant(user, "change", Device, constraints={"pk": master.pk}))

        form = rendered_link_form(client, _fresh(member))
        assert form is not None, "the page renders no Link form"
        client.post(*form)

        assert mapping_summary(_fresh(master)) == {"default": {"own": 9729}}

    def test_a_member_page_proposes_the_master_match_only_to_a_viewer_of_the_master(self, client, server):
        """The match carries the master's LibreNMS hostname, so a viewer of the member alone gets no proposal."""
        master, member = _chassis_master("vc-hidden-master", server, "198.18.10.18", 9706)
        client.force_login(make_user_with_perms("vc-hidden-master-viewer", PERMISSIONS, constraints={"pk": member.pk}))

        html = sync_page(client, _fresh(member)).content.decode()

        assert rendered_link_form(client, _fresh(member)) is None
        assert master.name not in html
        # The page shows no match to this viewer, so it must not wait for the LibreNMS lookup either.
        assert not any("198.18.10.18" in request["path"] for request in server.requests)

    @pytest.mark.parametrize("sees_master", [True, False], ids=["master-viewer", "member-viewer"])
    def test_a_member_page_shows_the_linked_master_details_only_to_a_viewer_of_the_master(
        self, client, server, sees_master
    ):
        """The master's LibreNMS hostname differs from the member, so the page finds a mismatch."""
        master, member = _chassis_master(f"vc-linked-{sees_master}", server, "198.18.10.20", 9708)
        seed_mapping(master, "default", own=9708)
        constraints = None if sees_master else {"pk": member.pk}
        client.force_login(make_user_with_perms(f"vc-linked-{sees_master}", PERMISSIONS, constraints=constraints))
        server.requests.clear()

        response = sync_page(client, _fresh(member))

        assert any(request["path"] == "/api/v0/devices/9708" for request in server.requests) is sees_master
        assert response.context["mismatched_device"] is sees_master
        assert (response.context.get("sysName") == master.name) is sees_master
        if not sees_master:
            assert master.name not in response.content.decode()

    @pytest.mark.parametrize("query", [{}, {"server_key": "gone"}], ids=["resolved", "blocked"])
    def test_a_member_page_renders_the_master_controls_to_a_writer_who_may_change_the_master(
        self, client, server, query
    ):
        """A change grant on the master lets the writer see it ("may see" is view or change), so its controls work."""
        master, member = _chassis_master(f"vc-change-only-{bool(query)}", server, "198.18.10.25", 9715)
        seed_mapping(master, "default", own=9715)
        seed_mapping(master, "other", own=9716)
        seed_mapping(master, "gone", own=9717)
        user = make_user_with_perms(f"vc-change-only-{bool(query)}", [])
        user = grant(user, "view", Device, constraints={"pk": member.pk})
        client.force_login(grant(user, "change", Device, constraints={"pk": master.pk}))

        response = sync_page(client, _fresh(member), **query)

        html = response.content.decode()
        routes = {
            route: reverse(f"plugins:netbox_librenms_plugin:{route}", kwargs={"pk": master.pk})
            for route in ("set_preferred_server", "edit_server_mapping")
        }
        assert response.context["can_unlink"] is True
        assert response.context["mapping_editor"]["owner_pk"] == master.pk
        assert response.context["can_manage_server_preference"] is True
        assert all(url in html for url in (*routes.values(), lifecycle_url(master))), html
        # The preference and editor handlers accept the change grant that showed their controls.
        client.post(routes["set_preferred_server"], {"object_type": "device", "server_key": "other"})
        server.register_device_row(9718, 9718)
        edit_mapping(client, master, "default", oob_id="9718", oob_type="idrac")
        assert mapping_summary(_fresh(master)) == {
            "default": {"own": 9715, "oob": 9718, "oob_type": "idrac"},
            "other": {"own": 9716},
            "gone": {"own": 9717},
            "preferred": "other",
        }
        token = offered_token(unlink_page(client, master))
        client.post(lifecycle_url(master), {"server_key": "default", FIELD: [token]})
        assert mapping_summary(_fresh(master)) == {"other": {"own": 9716}, "gone": {"own": 9717}, "preferred": "other"}

    @pytest.mark.parametrize("query", [{}, {"server_key": "gone"}], ids=["resolved", "blocked"])
    @pytest.mark.parametrize("sees_master", [True, False], ids=["master-viewer", "member-viewer"])
    def test_a_member_page_shows_the_master_mappings_only_to_a_viewer_of_the_master(
        self, client, server, sees_master, query
    ):
        """The Connections card holds the stored IDs of the master and the pk that its Unlink action opens."""
        master, member = _chassis_master(f"vc-cards-{sees_master}-{bool(query)}", server, "198.18.10.23", 9711)
        seed_mapping(master, "default", own=9711)
        seed_mapping(master, "other", own=9712)
        seed_mapping(master, "gone", own=9713)
        constraints = None if sees_master else {"pk": member.pk}
        client.force_login(
            make_user_with_perms(f"vc-cards-{sees_master}-{bool(query)}", PERMISSIONS, constraints=constraints)
        )

        response = sync_page(client, _fresh(member), **query)

        html = response.content.decode()
        rows = response.context["all_server_mappings"]
        assert {row.server_key for row in rows} == {"default", "other", "gone"}
        for librenms_id in (9711, 9712, 9713):
            assert (f"ID {librenms_id}" in html) is sees_master
        for librenms_id in (9711, 9712):
            assert (f"/device/device={librenms_id}/" in html) is sees_master
        assert ("data-unlink-server=" in html) is sees_master
        assert (lifecycle_url(master) in html) is sees_master
        # A viewer of the member alone gets the servers of the card without the IDs of the hidden owner.
        assert 'id="librenms-connections"' in html

    @pytest.mark.parametrize("sees_master", [True, False], ids=["master-viewer", "member-viewer"])
    def test_a_member_page_links_the_master_without_a_usable_mapping_only_for_a_viewer_of_the_master(
        self, client, server, sees_master
    ):
        master, member = _chassis_master(f"vc-recovery-{sees_master}", server, "198.18.10.24", 9714)
        seed_mapping(master, "gone", own=9714)
        constraints = None if sees_master else {"pk": member.pk}
        client.force_login(make_user_with_perms(f"vc-recovery-{sees_master}", PERMISSIONS, constraints=constraints))

        html = sync_page(client, _fresh(member), server_key="gone").content.decode()

        recovery = element_html(html, "librenms-server-selection-recovery")
        owner = "visible" if sees_master else "restricted"
        assert f'data-mapping-owner="{owner}"' in recovery
        assert (master.name in recovery) is sees_master
        master_page = reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": master.pk})
        assert (master_page in [anchor.get("href") for anchor in open_tags(recovery, "a")]) is sees_master
        assert (master_page in html) is sees_master
        assert (lifecycle_url(master) in html) is sees_master
        assert ("ID 9714" in html) is sees_master

    @pytest.mark.parametrize("page", ["blocked-member", "resolved-master"])
    @pytest.mark.parametrize("sees_winner", [True, False], ids=["winner-viewer", "hidden-winner"])
    def test_the_merge_banner_names_the_winner_only_to_a_viewer_of_the_winner(self, client, server, page, sees_winner):
        master, member = _chassis_master(f"vc-merged-{page}-{sees_winner}", server, "198.18.10.25", 9715)
        winner = make_device(f"merge-winner-{page}-{sees_winner}")
        blocked = page == "blocked-member"
        seed_mapping(master, "gone" if blocked else "default", migrated_to=winner.pk)
        viewed = member if blocked else master
        scope = [viewed.pk, master.pk, *([winner.pk] if sees_winner else [])]
        client.force_login(
            make_user_with_perms(f"vc-merged-{page}-{sees_winner}", PERMISSIONS, constraints={"pk__in": scope})
        )

        response = sync_page(client, _fresh(viewed), **({"server_key": "gone"} if blocked else {}))

        html = response.content.decode()
        assert response.context["migrated_to_marker"].device_id == winner.pk
        assert (winner.name in html) is sees_winner
        assert (winner.get_absolute_url() in html) is sees_winner
        assert f"id={winner.pk}" not in html

    def test_the_blocked_page_of_a_member_hides_the_merge_of_a_hidden_master(self, client, server):
        """The marker tells when and on which server the master was merged, so a viewer of the member gets no marker."""
        master, member = _chassis_master("vc-merged-hidden-master", server, "198.18.10.27", 9717)
        winner = make_device("merge-winner-hidden-master")
        seed_mapping(master, "gone", migrated_to=winner.pk)
        client.force_login(
            make_user_with_perms("vc-merged-hidden-master", PERMISSIONS, constraints={"pk__in": [member.pk, winner.pk]})
        )

        response = sync_page(client, _fresh(member), server_key="gone")

        assert response.context["server_selection_blocked"] is True
        assert response.context["migrated_to_marker"] is None
        assert winner.name not in response.content.decode()

    def test_a_merge_banner_names_a_winner_that_the_viewer_may_only_change(self, client, server):
        """A viewer sees an object through view or change, so change alone on the winner names it."""
        master, member = _chassis_master("vc-merged-change-only", server, "198.18.10.26", 9716)
        winner = make_device("merge-winner-change-only")
        seed_mapping(master, "default", migrated_to=winner.pk)
        user = make_user_with_perms("vc-merged-change-only", PERMISSIONS, constraints={"pk": master.pk})
        client.force_login(grant(user, "change", Device, constraints={"pk": winner.pk}))

        html = sync_page(client, _fresh(master)).content.decode()

        assert winner.name in html
        assert winner.get_absolute_url() in html

    def test_a_member_page_offers_no_add_device_for_a_master_without_a_match(self, linker, server):
        master, member = make_device("vc-no-match-master"), make_device("vc-no-match-member")
        chassis = make_virtual_chassis("vc-no-match-vc", master, member)
        chassis.master = master
        chassis.save()
        give_primary_ip(_fresh(master), "198.18.10.15/24")

        html = sync_page(linker, _fresh(member)).content.decode()

        assert sync_page(linker, _fresh(master)).context["show_add_device"] is True
        assert 'data-bs-target="#add-device-modal"' not in html
        assert 'id="add-device-modal"' not in html

    def test_a_chassis_without_a_master_renders_no_link_form(self, linker, server):
        master, member = _chassis_master("vc-no-master-form", server, "198.18.10.16", 9703)
        VirtualChassis.objects.filter(pk=master.virtual_chassis_id).update(master=None)

        assert rendered_link_form(linker, _fresh(member)) is None
        assert rendered_link_form(linker, _fresh(master)) is None

    def test_a_chassis_with_a_misplaced_mapping_renders_no_link_form(self, linker, server):
        master, member = _chassis_master("vc-misplaced-form", server, "198.18.10.17", 9704)
        seed_mapping(member, "other", own=9705)

        assert rendered_link_form(linker, _fresh(member)) is None
        assert rendered_link_form(linker, _fresh(master)) is None

    def test_a_link_on_a_chassis_without_a_master_refuses_without_a_write(self, linker, server):
        master, member = _chassis_master("vc-no-master", server, "198.18.10.13", 9702)
        token = page_token(linker, master)
        VirtualChassis.objects.filter(pk=master.virtual_chassis_id).update(master=None)
        before = domain_state()

        response = link(linker, master, [token])

        assert domain_state() == before
        assert NO_MASTER_MESSAGE in message_texts(response)
        assert sync_page(linker, member).context["chassis_owner_problem"]["problem"] == "no_master"

    def test_a_member_that_holds_mapping_data_after_the_offer_refuses_the_link(self, linker, server):
        master, member = _chassis_master("vc-other-linked", server, "198.18.10.2", 9710)
        token = page_token(linker, master)
        seed_mapping(member, "default", own=9711)
        before = domain_state()

        response = link(linker, master, [token])

        assert domain_state() == before
        assert MISPLACED_MESSAGE in message_texts(response)
        assert sync_page(linker, master).context["chassis_owner_problem"]["problem"] == "misplaced"

    def test_a_device_that_joins_a_linked_chassis_after_the_offer_is_refused(self, linker, server):
        device = _matched("device", "vc-joiner", server, "198.18.10.3", 9720)
        token = page_token(linker, device)
        _master, member = _chassis_master("vc-joined", server, "198.18.10.4", 9721)
        seed_mapping(member, "default", own=9722)
        device.virtual_chassis_id, device.vc_position = member.virtual_chassis_id, 3
        device.save()
        before = domain_state()

        response = link(linker, device, [token])

        assert domain_state() == before
        assert MISPLACED_MESSAGE in message_texts(response)


def _row_markers(html):
    """Return the ``data-migration-winner`` values of each table body row in *html*, one list per row."""
    from html.parser import HTMLParser

    class _Rows(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self.in_body = [], False

        def handle_starttag(self, name, attrs):
            attrs = dict(attrs)
            if name == "tbody":
                self.in_body = True
            elif self.in_body and name == "tr":
                self.rows.append([])
            elif self.in_body and self.rows and "data-migration-winner" in attrs:
                self.rows[-1].append(attrs["data-migration-winner"])

        def handle_endtag(self, name):
            if name == "tbody":
                self.in_body = False

    parser = _Rows()
    parser.feed(html)
    return parser.rows


def _merged_donor_tab(client, tab, winner_state):
    """Render *tab* of a merged donor with two interface IPs, for a viewer of the donor alone; return it and the winner."""
    from dcim.models import Interface
    from ipam.models import IPAddress

    from netbox_librenms_plugin.tests.conftest import make_interface, make_ip

    winner = make_device(f"tab-merge-winner-{tab}-{winner_state}")
    donor = make_device(f"tab-merge-donor-{tab}-{winner_state}")
    for index in (1, 2):
        make_ip(
            f"198.18.52.{index}/24", assigned_object=make_interface(donor, f"Ethernet{index}", iface_type="1000base-t")
        )
    seed_mapping(donor, "default", migrated_to=winner.pk)
    winner_pk, winner_name = winner.pk, winner.name
    if winner_state == "missing":
        winner.delete()
    user = make_user_with_perms(f"tab-merge-{tab}-{winner_state}", PERMISSIONS, constraints={"pk": donor.pk})
    for model in (Interface, IPAddress):
        for action in ("view", "change"):
            user = grant(user, action, model)
    client.force_login(user)
    url = reverse(f"plugins:netbox_librenms_plugin:{tab}", args=[donor.pk])
    html = client.post(url, {"server_key": "removed"}, HTTP_HX_REQUEST="true").content.decode()
    return html, winner_pk, winner_name


@pytest.mark.django_db
@pytest.mark.parametrize("tab", ["device_interface_sync", "device_ipaddress_sync"])
@pytest.mark.parametrize("winner_state", ["hidden", "missing"])
def test_a_tab_partial_tells_a_hidden_merge_winner_apart_from_a_deleted_one(client, server, tab, winner_state):
    """A hidden winner is not a deleted one: the tab does not call it missing, and it shows no name or pk."""
    import re

    html, winner_pk, winner_name = _merged_donor_tab(client, tab, winner_state)

    assert set(re.findall(r'data-migration-winner="([^"]+)"', html)) == {winner_state}
    assert winner_name not in html
    assert f"id={winner_pk}" not in html


@pytest.mark.django_db
@pytest.mark.parametrize("winner_state", ["hidden", "missing"])
def test_each_ip_move_row_tells_a_hidden_merge_winner_apart_from_a_deleted_one(client, server, winner_state):
    """The alert above the table and each Move cell say, each on its own, whether the winner is hidden or missing."""
    from netbox_librenms_plugin.tests._html_helpers import open_tags

    html, _winner_pk, _winner_name = _merged_donor_tab(client, "device_ipaddress_sync", winner_state)

    rows = _row_markers(element_html(html, "librenms-ipaddress-migrate-table"))
    alerts = [tag["data-migration-winner"] for tag in open_tags(html, "div") if "data-migration-winner" in tag]

    assert len(rows) == 2
    assert rows == [[winner_state]] * len(rows)
    assert alerts == [winner_state]


@pytest.mark.django_db
def test_the_ip_tab_checks_once_whether_its_merge_winner_exists(client, server):
    """The alert and each Move cell tell a hidden winner from a deleted one with one query for the page."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        html, winner_pk, _winner_name = _merged_donor_tab(client, "device_ipaddress_sync", "hidden")

    assert html.count('data-migration-winner="hidden"') == 3
    exists = f'FROM "dcim_device" WHERE "dcim_device"."id" = {winner_pk} LIMIT 1'
    assert len([query for query in queries if exists in query["sql"]]) == 1


@transactional_db_with_all_apps()
def test_a_member_link_that_commits_while_the_link_waits_makes_it_stale(server):
    """The Link locks every chassis member, so a member's link that is open meanwhile commits first."""
    import queue

    from django.db import close_old_connections, connection

    from netbox_librenms_plugin.tests.conftest import bounded_executor
    from netbox_librenms_plugin.tests.lock_conflict_helpers import backend_pid, second_connection, wait_for_lock_wait

    master, member = _chassis_master("vc-race", server, "198.18.10.5", 9730)
    client = Client()
    client.force_login(make_user_with_perms("vc-race-writer", PERMISSIONS))
    token = page_token(client, master)
    pids = queue.Queue()

    def link_master():
        close_old_connections()
        try:
            pids.put(backend_pid(connection))
            return link(client, master, [token])
        finally:
            connection.close()

    with second_connection() as other, bounded_executor(max_workers=1) as executor:
        seed_mapping_row(member, seed_mapping(Device(), "default", own=9731, save=False), connection=other)
        future = executor.submit(link_master)
        try:
            wait_for_lock_wait(other, pids.get(timeout=10))
        finally:
            other.commit()
        response = future.result(timeout=30)

    assert mapping_summary(_fresh(master)) == {}
    assert mapping_summary(_fresh(member)) == {"default": {"own": 9731}}
    assert "assumptions.chassis.owner" in stale_paths(response, master.name)


@transactional_db_with_all_apps()
def test_a_member_linked_while_the_page_probes_gets_no_link_offer_and_the_page_refuses(server):
    """The page chose the master before its probe; the probe answers after another member got a link."""
    from django.db import connection as server_connection

    from netbox_librenms_plugin.assessment.mapping_lifecycle import read_link_assessment
    from netbox_librenms_plugin.confirmation_intent import context_for
    from netbox_librenms_plugin.librenms_api import build_librenms_api

    master, member = _chassis_master("vc-probe-race", server, "198.18.10.7", 9740)
    record = {"device_id": 9740, "hostname": master.name, "sysName": master.name}

    def link_the_member_then_answer(**_request):
        try:
            seed_mapping(Device.objects.get(pk=member.pk), "default", own=9741)
        finally:
            server_connection.close()
        return 200, {"status": "ok", "devices": [record]}

    server.register("/api/v0/devices/198.18.10.7", link_the_member_then_answer)
    user = make_user_with_perms("vc-probe-race-writer", PERMISSIONS)
    client = Client()
    client.force_login(user)

    assessment = read_link_assessment(master, build_librenms_api("default"), context_for(user, master, "default"))
    seed_mapping_row(_fresh(member), Device())
    response = client.get(reverse("plugins:netbox_librenms_plugin:device_librenms_sync", args=[master.pk]))

    assert (assessment.state.value, assessment.match.librenms_id, assessment.offer) == ("not_host", 9740, None)
    # The page load makes the member a holder again, so the chassis has no owner and the page refuses.
    assert response.status_code == 409
    assert MISPLACED_MESSAGE in unescape(response.content.decode())
    assert mapping_summary(_fresh(master)) == {}
    assert mapping_summary(_fresh(member)) == {"default": {"own": 9741}}


@transactional_db_with_all_apps()
def test_a_device_that_rejoins_its_chassis_before_the_lock_is_refused(server):
    """The Link reads no chassis, so it locks none; the device rejoins before its row lock."""
    from dcim.models import Device as DeviceModel
    from django.db import connection

    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection

    master, member = _chassis_master("vc-rejoin", server, "198.18.10.9", 9750)
    chassis_id, position = master.virtual_chassis_id, master.vc_position
    client = Client()
    client.force_login(make_user_with_perms("vc-rejoin-writer", PERMISSIONS))
    token = page_token(client, master)
    DeviceModel.objects.filter(pk=master.pk).update(virtual_chassis=None, vc_position=None)
    rejoined = []

    def rejoin_after_the_chassis_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not rejoined and sql.startswith('SELECT "dcim_device"."virtual_chassis_id" AS'):
            rejoined.append(True)
            with second_connection() as other:
                commit_row_change(
                    other, DeviceModel, master.pk, {"virtual_chassis_id": chassis_id, "vc_position": position}
                )
        return result

    with connection.execute_wrapper(rejoin_after_the_chassis_read):
        response = link(client, master, [token])

    assert rejoined
    assert mapping_summary(_fresh(master)) == {}
    assert "assumptions.chassis" in stale_paths(response, master.name)


@pytest.mark.django_db
def test_the_status_list_offers_the_link_of_a_chassis_on_its_master_only(linker, server):
    master, member = _chassis_master("vc-server-owner", server, "198.18.10.11", 9760)
    register_match(server, "vc-server-owner-member", 9762, hostname=member.name)

    rows = _status_rows(status_list(linker, "device", q="vc-server-owner", server_key="default"))

    assert rows[master.pk].token
    assert member.pk not in rows


@pytest.mark.django_db
def test_the_status_list_offers_no_link_in_a_chassis_with_misplaced_mappings(linker, server):
    master, member = _chassis_master("vc-misplaced-owner", server, "198.18.10.14", 9763)
    seed_mapping(member, "other", own=9761)

    response = status_list(linker, "device", q="vc-misplaced-owner", server_key="default")

    assert _status_rows(response) == {}
    assert 'data-owner-problem="misplaced"' in response.content.decode()
    assert mapping_summary(_fresh(master)) == {}
