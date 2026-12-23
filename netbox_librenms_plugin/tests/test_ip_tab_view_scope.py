"""
The IP tab uses only the NetBox objects that the actor may view: the table, the row read, the VRF choice and the sync.

Each test stores an IP snapshot, then renders, reads, chooses or syncs it through real requests with real
object permissions. A hidden object must never reach the HTML or a signed payload, and a hidden object
must block a row instead of letting it fall back to a visible one. The tab offers a blocked row for no
selection, so the writer's own refusal of such a row is driven directly.
"""

import json
import re
from ipaddress import ip_interface

import pytest
from dcim.models import Device, Interface
from django.core import signing
from django.urls import reverse
from ipam.models import VRF, IPAddress
from users.models import ObjectPermission
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    make_device,
    make_interface,
    make_ip,
    make_virtual_chassis_members,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import ip_address_row, seed_ip_snapshot
from netbox_librenms_plugin.tests.view_test_helpers import (
    grant,
    ip_tab,
    make_user_with_perms,
    read_ip_row,
    select_ip_rows,
    submit_ip_selection,
    write_ip_rows,
)
from netbox_librenms_plugin.views.sync.ip_addresses import IP_CONFLICT_SIGNING_SALT

pytestmark = pytest.mark.django_db

SERVER_KEY = "default"
# The IP view grant of a limited reader: an address with another status is hidden.
VISIBLE_STATUS = {"status": "active"}
HIDDEN_STATUS = "reserved"
ROW_RE = re.compile(r"<tr[^>]*data-interface=\"([^\"]+)\"[^>]*>(.*?)</tr>", re.S)


def _servers(settings, *keys):
    configure_librenms_servers(
        settings, {key: {"librenms_url": f"https://{key}.librenms.example.com", "api_token": "t"} for key in keys}
    )


def _seed(subject, rows, *, server_key=SERVER_KEY, management_ip=""):
    """Store an IP snapshot of *rows*: ``(address, prefix_length, port_id, port_name)``."""
    ports = {port_id: {"port_id": port_id, "ifName": name, "ifDescr": name} for _a, _p, port_id, name in rows}
    seed_ip_snapshot(
        subject,
        [ip_address_row(address, port_id, prefix_length) for address, prefix_length, port_id, _name in rows],
        list(ports.values()),
        device={"ip": management_ip},
        server_key=server_key,
    )


def _device(name, *interface_names, servers=(SERVER_KEY,)):
    device = make_device(name)
    for key in servers:
        seed_mapping(device, key, own=42)
    return device, [make_interface(device, interface, iface_type="1000base-t") for interface in interface_names]


def _reader(name, *, ip_view=VISIBLE_STATUS, owner=Device, interface=Interface, owner_view=None, interface_view=None):
    """A real user who may sync IPs; *ip_view* constrains the view and the change grant on IPs, as either one shows an IP."""
    user = make_user_with_perms(f"{name}-user", [("view", VRF), ("add", IPAddress)])
    user = grant(user, "view", owner, constraints=owner_view)
    user = grant(user, "view", interface, constraints=interface_view)
    user = grant(user, "change", IPAddress, constraints=ip_view)
    return grant(user, "view", IPAddress, constraints=ip_view)


def _object_type(subject):
    return "virtualmachine" if isinstance(subject, VirtualMachine) else "device"


def _fragment(client, subject, server_key=SERVER_KEY):
    response = client.get(
        reverse(
            "plugins:netbox_librenms_plugin:sync_cache_fragment",
            kwargs={"object_type": _object_type(subject), "pk": subject.pk, "tab": "ipaddresses"},
        ),
        {"server_key": server_key},
    )
    assert response.status_code == 200
    return response.content.decode()


def _rows(html):
    return dict(ROW_RE.findall(html))


def _selectable(row_html):
    """Return whether the row offers an enabled selection checkbox."""
    boxes = re.findall(r'<input[^>]*name="select"[^>]*>', row_html)
    return any("disabled" not in box for box in boxes)


def _actions(row_html):
    """Return whether the row offers a write action: a row button, a VRF create or a VRF suggestion."""
    return any(marker in row_html for marker in ('name="sync_one"', 'name="create_vrf"', "mdi-lightbulb-on-outline"))


def _choose(client, subject, row_id, vrf_id, *, server_key=SERVER_KEY):
    """Post the VRF choice command of one row, as the row's VRF select does."""
    table = ip_tab(client, subject, server_key=server_key).table
    return client.post(
        table["data-choice-url"],
        {
            "draft_id": table["data-draft-id"],
            "expected_revision": table["data-draft-revision"],
            "row": row_id,
            "value": vrf_id,
        },
    )


def _sync(client, subject, row_ids, *, server_key=SERVER_KEY, vrfs=None, **extra):
    """Select *row_ids* through the tab's draft and submit them; with no rows, post *extra* alone (a confirmation)."""
    extra = {"set-primary-ip-toggle": "off", **extra}
    if row_ids:
        return submit_ip_selection(
            client,
            subject,
            list(row_ids),
            server_key=server_key,
            vrfs=vrfs,
            headers={"HTTP_HX_REQUEST": "true"},
            **extra,
        )
    return client.post(
        reverse(
            "plugins:netbox_librenms_plugin:sync_device_ip_addresses",
            kwargs={"object_type": _object_type(subject), "pk": subject.pk},
        ),
        {"server_key": server_key, **extra},
        HTTP_HX_REQUEST="true",
    )


def _write(subject, user, selected, *, server_key=SERVER_KEY, **extra):
    """Run the writer on rows the tab offers for no selection: *selected* maps each row ID to its VRF pk or None."""
    return write_ip_rows(subject, user, selected, server_key=server_key, **{"set-primary-ip-toggle": "off", **extra})


def _offered(client, subject, row_id, server_key=SERVER_KEY):
    """Return whether the tab offers the row for selection: it renders the row's evidence."""
    return "data-evidence" in ip_tab(client, subject, server_key=server_key).rows[row_id]


def _intents(html):
    """Return each signed conflict intent the response carries, decoded as the writer decodes it."""
    tokens = re.findall(r'name="conflict_intent" value="([^"]*)"', html)
    return [signing.loads(token, salt=IP_CONFLICT_SIGNING_SALT) for token in tokens]


def _hide_ip_again(user, constraints):
    """Narrow the user's IP view and change grants after the fact, as an administrator would."""
    for action in ("view", "change"):
        (permission,) = ObjectPermission.objects.filter(users=user, actions=[action], object_types__model="ipaddress")
        permission.constraints = constraints
        permission.save()


# =============================================================================
# The table
# =============================================================================


class TestABlockedAddressRendersNoIdentity:
    """Any NetBox address with the row's exact address that the actor cannot view blocks the row."""

    @pytest.mark.parametrize(
        ("address", "prefix_length", "where"),
        [
            pytest.param("198.18.101.10", 24, "target", id="on-the-target-interface"),
            pytest.param("198.18.101.11", 24, "other", id="on-another-interface"),
            pytest.param("198.18.101.12", 24, "vrf", id="in-another-vrf"),
            pytest.param("2001:db8:101::12", 64, "vrf", id="ipv6"),
            pytest.param("::192.0.2.1", 128, "unassigned", id="ipv4-compatible-ipv6"),
        ],
    )
    def test_a_hidden_exact_match_blocks_the_row(self, client, settings, address, prefix_length, where):
        _servers(settings, SERVER_KEY)
        device, (eth1, eth2) = _device(f"ip-scope-hidden-{where}-{prefix_length}", "eth1", "eth2")
        row_id = str(ip_interface(f"{address}/{prefix_length}"))
        assigned = {"target": eth1, "other": eth2}.get(where)
        hidden = make_ip(row_id, assigned_object=assigned, status=HIDDEN_STATUS)
        if where == "vrf":
            hidden.vrf = VRF.objects.create(name=f"VRF {address}")
            hidden.save()
        _seed(device, [(address, prefix_length, 7101, "eth1")])
        client.force_login(_reader(f"ip-scope-hidden-{where}-{prefix_length}"))

        html = _fragment(client, device)

        row = _rows(html)[row_id]
        assert hidden.get_absolute_url() not in html
        assert not _selectable(row)
        assert not _actions(row)

    def test_a_visible_duplicate_of_a_hidden_address_is_blocked_too(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-mixed", "eth1")
        visible = make_ip("198.18.102.10/24", assigned_object=eth1)
        hidden = make_ip("198.18.102.10/24", status=HIDDEN_STATUS)
        hidden.vrf = VRF.objects.create(name="Mixed VRF")
        hidden.save()
        _seed(device, [("198.18.102.10", 24, 7102, "eth1")])
        client.force_login(_reader("ip-scope-mixed"))

        html = _fragment(client, device)

        row = _rows(html)["198.18.102.10/24"]
        assert visible.get_absolute_url() not in html
        assert hidden.get_absolute_url() not in html
        assert not _selectable(row)

    def test_a_visible_address_in_a_hidden_vrf_is_blocked(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-hidden-vrf", "eth1")
        secret = VRF.objects.create(name="Secret VRF")
        visible_vrf = VRF.objects.create(name="Visible VRF")
        ip = make_ip("198.18.103.10/24", assigned_object=eth1)
        ip.vrf = secret
        ip.save()
        _seed(device, [("198.18.103.10", 24, 7103, "eth1")])
        user = _reader("ip-scope-hidden-vrf")
        (vrf_grant,) = ObjectPermission.objects.filter(users=user, actions=["view"], object_types__model="vrf")
        vrf_grant.constraints = {"name": visible_vrf.name}
        vrf_grant.save()
        client.force_login(user)

        html = _fragment(client, device)

        row = _rows(html)["198.18.103.10/24"]
        assert ip.get_absolute_url() not in html
        assert f'value="{secret.pk}"' not in row and secret.name not in html
        assert not _selectable(row)

    @pytest.mark.parametrize("hidden_by", ["interface", "owner"])
    def test_a_visible_address_on_a_hidden_interface_is_blocked_and_never_signed(self, client, settings, hidden_by):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device(f"ip-scope-held-{hidden_by}", "eth1")
        holder_device = device if hidden_by == "interface" else make_device(f"ip-scope-holder-{hidden_by}")
        holder = make_interface(holder_device, "eth9", iface_type="1000base-t")
        ip = make_ip("198.18.104.10/24", assigned_object=holder)
        _seed(device, [("198.18.104.10", 24, 7104, "eth1")])
        if hidden_by == "interface":
            user = _reader("ip-scope-held-interface", ip_view=None, interface_view={"name": "eth1"})
        else:
            user = _reader("ip-scope-held-owner", ip_view=None, owner_view={"pk": device.pk})
        client.force_login(user)

        html = _fragment(client, device)
        written = _write(device, user, {"198.18.104.10/24": None})

        row = _rows(html)["198.18.104.10/24"]
        assert ip.get_absolute_url() not in html
        assert not _selectable(row)
        assert not _offered(client, device, "198.18.104.10/24")
        assert not _actions(row)
        for conflict in written.results["conflicts"]:
            if conflict["intent"]:
                payload = signing.loads(conflict["intent"], salt=IP_CONFLICT_SIGNING_SALT)
                assert payload["ip_state"]["assigned_object_id"] != str(holder.pk)
        ip.refresh_from_db()
        assert ip.assigned_object_id == holder.pk

    def test_two_readers_with_different_grants_read_one_snapshot_in_both_orders(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-two-readers", "eth1")
        hidden = make_ip("198.18.105.10/24", assigned_object=eth1, status=HIDDEN_STATUS)
        _seed(device, [("198.18.105.10", 24, 7105, "eth1")])
        limited = _reader("ip-scope-two-readers-limited")
        full = _reader("ip-scope-two-readers-full", ip_view=None)

        seen = []
        for order in ((limited, full), (full, limited)):
            for user in order:
                client.force_login(user)
                seen.append((user, hidden.get_absolute_url() in _fragment(client, device)))

        assert seen == [(limited, False), (full, True), (full, True), (limited, False)]


# =============================================================================
# Port bindings on interfaces or owners the actor cannot view
# =============================================================================


class TestAWithheldBindingNeverFallsBackByName:
    """A port bound on a hidden interface resolves to it and is withheld; a visible namesake never takes the IP."""

    @staticmethod
    def _chassis(tag):
        """Return the page member, its visible eth1, and a hidden member's eth1 bound to port 7201."""
        _chassis, (page, hidden_member) = make_virtual_chassis_members(tag)
        seed_mapping(page, SERVER_KEY, own=42)
        visible_eth1 = make_interface(page, "eth1", iface_type="1000base-t")
        bound = make_interface(hidden_member, "eth1", iface_type="1000base-t")
        seed_mapping(bound, SERVER_KEY, own=7201)
        _seed(page, [("198.18.106.10", 24, 7201, "eth1")])
        return page, visible_eth1

    def _client(self, client, settings, tag, page, extra=()):
        _servers(settings, SERVER_KEY)
        user = _reader(tag, owner_view={"pk": page.pk})
        for action, model in extra:
            user = grant(user, action, model)
        client.force_login(user)
        self.user = user
        return client

    def test_the_table_withholds_the_row(self, client, settings):
        page, visible_eth1 = self._chassis("ip-scope-withheld-table")
        client = self._client(client, settings, "ip-scope-withheld-table", page)

        html = _fragment(client, page)

        row = _rows(html)["198.18.106.10/24"]
        assert visible_eth1.get_absolute_url() not in row
        assert not _selectable(row)
        assert not _actions(row)

    def test_the_row_read_withholds_the_row(self, client, settings):
        page, visible_eth1 = self._chassis("ip-scope-withheld-verify")
        client = self._client(client, settings, "ip-scope-withheld-verify", page)

        row = read_ip_row(client, page, "198.18.106.10/24")

        assert row.selectable is False
        assert 'name="sync_one"' not in row.status
        assert visible_eth1.get_absolute_url() not in row.html
        # A withheld row takes no VRF choice either.
        assert _choose(client, page, "198.18.106.10/24", "").status_code == 404

    @pytest.mark.parametrize("create_missing", ["off", "on"])
    def test_the_sync_refuses_the_row_and_creates_nothing(self, client, settings, create_missing):
        page, visible_eth1 = self._chassis(f"ip-scope-withheld-sync-{create_missing}")
        client = self._client(
            client,
            settings,
            f"ip-scope-withheld-sync-{create_missing}",
            page,
            extra=(("add", Interface), ("change", Interface)),
        )
        interfaces_before = Interface.objects.count()

        assert not _offered(client, page, "198.18.106.10/24")
        _write(
            page,
            self.user,
            {"198.18.106.10/24": None},
            **{"create-missing-interfaces-toggle": create_missing},
        )

        assert not IPAddress.objects.filter(address="198.18.106.10/24").exists()
        assert Interface.objects.count() == interfaces_before

    def test_a_binding_counts_only_on_the_server_of_the_snapshot(self, client, settings):
        _servers(settings, "alpha", "beta")
        device, (visible_if, hidden_if) = _device("ip-scope-two-servers", "eth1", "eth9", servers=("alpha", "beta"))
        seed_mapping(hidden_if, "alpha", own=7202)
        seed_mapping(visible_if, "beta", own=7202)
        for server_key in ("alpha", "beta"):
            _seed(device, [("198.18.107.10", 24, 7202, "eth1")], server_key=server_key)
        user = _reader("ip-scope-two-servers", interface_view={"name": "eth1"})
        client.force_login(user)

        on_beta = _rows(_fragment(client, device, "beta"))["198.18.107.10/24"]
        on_alpha = _rows(_fragment(client, device, "alpha"))["198.18.107.10/24"]
        assert not _offered(client, device, "198.18.107.10/24", "alpha")
        _write(device, user, {"198.18.107.10/24": None}, server_key="alpha")

        assert visible_if.get_absolute_url() in on_beta
        assert visible_if.get_absolute_url() not in on_alpha
        assert not _selectable(on_alpha)
        assert not IPAddress.objects.filter(address="198.18.107.10/24").exists()


# =============================================================================
# The row read and the VRF choice
# =============================================================================


class TestTheRowReadAndTheChoiceAnswerAsTheTable:
    def test_a_hidden_exact_match_is_not_selectable(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-verify-hidden", "eth1")
        hidden = make_ip("198.18.108.10/24", assigned_object=eth1, status=HIDDEN_STATUS)
        _seed(device, [("198.18.108.10", 24, 7108, "eth1")])
        client.force_login(_reader("ip-scope-verify-hidden"))

        row = read_ip_row(client, device, "198.18.108.10/24")

        assert row.selectable is False
        assert hidden.get_absolute_url() not in row.html

    @pytest.mark.parametrize("which", ["hidden", "missing"])
    def test_a_hidden_or_missing_vrf_answers_404(self, client, settings, which):
        _servers(settings, SERVER_KEY)
        device, _interfaces = _device(f"ip-scope-verify-vrf-{which}", "eth1")
        secret = VRF.objects.create(name=f"Secret {which}")
        _seed(device, [("198.18.109.10", 24, 7109, "eth1")])
        user = _reader(f"ip-scope-verify-vrf-{which}")
        (vrf_grant,) = ObjectPermission.objects.filter(users=user, actions=["view"], object_types__model="vrf")
        vrf_grant.constraints = {"name": "Visible VRF"}
        vrf_grant.save()
        client.force_login(user)
        vrf_id = secret.pk if which == "hidden" else secret.pk + 1000

        response = _choose(client, device, "198.18.109.10/24", str(vrf_id))

        assert response.status_code == 404
        assert secret.name not in response.content.decode()

    def test_a_malformed_vrf_answers_400(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, _interfaces = _device("ip-scope-verify-vrf-malformed", "eth1")
        _seed(device, [("198.18.110.10", 24, 7110, "eth1")])
        client.force_login(_reader("ip-scope-verify-vrf-malformed"))

        assert _choose(client, device, "198.18.110.10/24", "abc").status_code == 400

    def test_an_address_without_a_cached_row_is_refused(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-verify-no-row", "eth1")
        _seed(device, [("198.18.111.10", 24, 7111, "eth1")])
        client.force_login(_reader("ip-scope-verify-no-row"))
        row_url = ip_tab(client, device).rows["198.18.111.10/24"]["hx-get"].replace("198.18.111.10", "198.18.111.99")

        choice = _choose(client, device, "198.18.111.99/24", "")
        read = client.get(row_url)

        for response in (choice, read):
            assert response.status_code == 404
            assert eth1.get_absolute_url() not in response.content.decode()

    def test_a_hidden_address_of_the_host_blocks_the_row_only_in_its_own_vrf(self, client, settings):
        """The writer refuses the host in Global, so the table and the row read offer the row only in another VRF."""
        _servers(settings, SERVER_KEY)
        device, _interfaces = _device("ip-scope-host-block", "eth1")
        other = VRF.objects.create(name="ip-scope-host-block-other")
        third = VRF.objects.create(name="ip-scope-host-block-third")
        hidden = make_ip("198.18.141.10/16", status=HIDDEN_STATUS)
        IPAddress.objects.create(address="198.18.141.10/20", vrf=third, status=HIDDEN_STATUS)
        _seed(device, [("198.18.141.10", 24, 7141, "eth1")])
        client.force_login(_reader("ip-scope-host-block"))

        tab = ip_tab(client, device)
        in_global = read_ip_row(client, device, "198.18.141.10/24")
        in_other = read_ip_row(client, device, "198.18.141.10/24", vrf=str(other.pk))
        in_third = read_ip_row(client, device, "198.18.141.10/24", vrf=str(third.pk))

        assert "data-evidence" not in tab.rows["198.18.141.10/24"]
        assert in_global.selectable is False
        # The VRF select stays open, so the user can pick a VRF where no hidden address holds the host.
        assert "disabled" not in re.search(r"<select[^>]*vrf-select[^>]*>", in_global.html).group(0)
        assert in_other.selectable is True
        assert in_third.selectable is False
        for html in (tab.html, in_global.html, in_other.html, in_third.html):
            assert "198.18.141.10/16" not in html
            assert hidden.get_absolute_url() not in html

    def test_an_address_hidden_after_the_assessment_is_not_selectable(self, client, settings, monkeypatch):
        """The VRF choice reads the address again after the assessment, and a block it finds then refuses the row."""
        from netbox_librenms_plugin import sync_rows

        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-verify-late", "eth1")
        existing = make_ip("198.18.142.10/24", assigned_object=eth1)
        other = VRF.objects.create(name="ip-scope-verify-late-other")
        _seed(device, [("198.18.142.10", 24, 7142, "eth1")])
        client.force_login(_reader("ip-scope-verify-late"))
        # Another VRF: no address of the host is there, so only the address block refuses the row.
        select_ip_rows(client, device, [], vrfs={"198.18.142.10/24": str(other.pk)})
        row_url = ip_tab(client, device).rows["198.18.142.10/24"]["hx-get"]
        assess = sync_rows.assess

        def assess_then_hide(*args, **kwargs):
            # Another request hides the address after this row read assessed the row.
            assessment = assess(*args, **kwargs)
            IPAddress.objects.filter(pk=existing.pk).update(status=HIDDEN_STATUS)
            return assessment

        monkeypatch.setattr(sync_rows, "assess", assess_then_hide)
        response = client.get(row_url)

        assert response.status_code == 200
        assert not _selectable(response.content.decode())
        assert existing.get_absolute_url() not in response.content.decode()


# =============================================================================
# The writer
# =============================================================================


class TestTheWriterRefusesWhatTheActorCannotView:
    def test_a_hidden_holder_is_never_unchanged_or_the_primary_ip(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-writer-unchanged", "eth1")
        hidden = make_ip("198.18.112.10/24", assigned_object=eth1, status=HIDDEN_STATUS)
        _seed(device, [("198.18.112.10", 24, 7112, "eth1")], management_ip="198.18.112.10")
        user = grant(_reader("ip-scope-writer-unchanged"), "change", Device)
        client.force_login(user)

        assert not _offered(client, device, "198.18.112.10/24")
        _write(device, user, {"198.18.112.10/24": None}, **{"set-primary-ip-toggle": "on"})

        device.refresh_from_db()
        assert device.primary_ip4_id is None
        hidden.refresh_from_db()
        assert hidden.assigned_object_id == eth1.pk

    def test_a_hidden_same_host_row_is_neither_named_nor_signed(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-writer-host", "eth1")
        hidden = make_ip("198.18.113.10/16", status=HIDDEN_STATUS)
        _seed(device, [("198.18.113.10", 24, 7113, "eth1")])
        user = _reader("ip-scope-writer-host")
        client.force_login(user)

        assert not _offered(client, device, "198.18.113.10/24")
        written = _write(device, user, {"198.18.113.10/24": None})

        assert not any("198.18.113.10/16" in message for message in written.messages)
        intents = [conflict["intent"] for conflict in written.results["conflicts"] if conflict["intent"]]
        assert all(signing.loads(i, salt=IP_CONFLICT_SIGNING_SALT)["ip_pk"] != str(hidden.pk) for i in intents)
        assert not IPAddress.objects.filter(address="198.18.113.10/24").exists()
        hidden.refresh_from_db()
        assert str(hidden.address) == "198.18.113.10/16"

    @transactional_db_with_all_apps()
    def test_a_vrf_hidden_while_the_sync_waits_for_its_locks_gets_no_address(self, client, settings, monkeypatch):
        """No address holds the row yet; another transaction hides the selected VRF before the row locks."""
        from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-writer-vrf-race", "eth1")
        seed_mapping(eth1, SERVER_KEY, own=7143)
        vrf = VRF.objects.create(name="Visible VRF")
        _seed(device, [("198.18.143.10", 24, 7143, "eth1")])
        user = _reader("ip-scope-writer-vrf-race")
        (vrf_grant,) = ObjectPermission.objects.filter(users=user, actions=["view"], object_types__model="vrf")
        vrf_grant.constraints = {"name": "Visible VRF"}
        vrf_grant.save()
        client.force_login(user)
        real_lock = SyncIPAddressesView._lock_target_interface
        commits = []

        with second_connection() as other:

            def lock_after_a_concurrent_commit(self, *args, **kwargs):
                if not commits:
                    commit_row_change(other, VRF, vrf.pk, {"name": "Hidden VRF"})
                    commits.append(vrf.pk)
                return real_lock(self, *args, **kwargs)

            monkeypatch.setattr(SyncIPAddressesView, "_lock_target_interface", lock_after_a_concurrent_commit)
            response = _sync(client, device, ["198.18.143.10/24"], vrfs={"198.18.143.10/24": str(vrf.pk)})

        assert commits == [vrf.pk]
        assert "Hidden VRF" not in response.content.decode()
        assert not IPAddress.objects.filter(address="198.18.143.10/24").exists()

    @transactional_db_with_all_apps()
    def test_an_address_hidden_while_the_sync_waits_for_its_locks_is_never_named_or_signed(
        self, client, settings, monkeypatch
    ):
        """Another transaction hides the other-prefix address after the first read and before the row locks."""
        from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-writer-race", "eth1")
        seed_mapping(eth1, SERVER_KEY, own=7120)
        existing = make_ip("198.18.120.10/25")
        _seed(device, [("198.18.120.10", 24, 7120, "eth1")])
        client.force_login(_reader("ip-scope-writer-race"))
        real_lock = SyncIPAddressesView._lock_target_interface
        commits = []

        with second_connection() as other:

            def lock_after_a_concurrent_commit(self, *args, **kwargs):
                if not commits:
                    commit_row_change(other, IPAddress, existing.pk, {"status": HIDDEN_STATUS})
                    commits.append(existing.pk)
                return real_lock(self, *args, **kwargs)

            monkeypatch.setattr(SyncIPAddressesView, "_lock_target_interface", lock_after_a_concurrent_commit)
            response = _sync(client, device, ["198.18.120.10/24"])

        html = response.content.decode()
        assert commits == [existing.pk]
        assert "198.18.120.10/25" not in html
        assert all(payload.get("ip_pk") != str(existing.pk) for payload in _intents(html))
        assert not IPAddress.objects.filter(address="198.18.120.10/24").exists()

    @transactional_db_with_all_apps()
    def test_a_port_bound_on_a_hidden_interface_while_the_sync_waits_for_its_locks_is_refused(
        self, client, settings, monkeypatch
    ):
        """The port first resolves by name to a visible interface; another transaction then binds it to a hidden one."""
        from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        _servers(settings, SERVER_KEY)
        device, (eth5, hidden) = _device("ip-scope-writer-rebind", "eth5", "private-b")
        _seed(device, [("198.18.130.10", 24, 7130, "eth5")])
        client.force_login(_reader("ip-scope-writer-rebind", interface_view={"name__startswith": "eth"}))
        seed_mapping(hidden, SERVER_KEY, own=7130, save=False)
        bound_value = json.dumps(hidden.custom_field_data)
        real_lock = SyncIPAddressesView._lock_target_interface
        commits = []

        with second_connection() as other:

            def lock_after_a_concurrent_binding(self, *args, **kwargs):
                if not commits:
                    with other.cursor() as cursor:
                        cursor.execute(
                            'UPDATE "dcim_interface" SET "custom_field_data" = %s::jsonb WHERE id = %s',
                            [bound_value, hidden.pk],
                        )
                    other.commit()
                    commits.append(hidden.pk)
                return real_lock(self, *args, **kwargs)

            monkeypatch.setattr(SyncIPAddressesView, "_lock_target_interface", lock_after_a_concurrent_binding)
            response = _sync(client, device, ["198.18.130.10/24"])

        assert commits == [hidden.pk]
        assert "private-b" not in response.content.decode()
        assert not IPAddress.objects.filter(address="198.18.130.10/24").exists()

    @transactional_db_with_all_apps()
    def test_a_hidden_member_that_joins_the_chassis_while_the_sync_waits_for_its_locks_refuses_the_row(
        self, client, settings, monkeypatch
    ):
        """The port first resolves by name on the page; then a hidden device that holds its binding joins the chassis."""
        from dcim.models import VirtualChassis

        from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection
        from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

        _servers(settings, SERVER_KEY)
        device, (eth6,) = _device("ip-scope-writer-join", "eth6")
        chassis = VirtualChassis.objects.create(name="ip-scope-writer-join-vc", master=device)
        device.virtual_chassis, device.vc_position = chassis, 1
        device.save()
        joining = make_device("ip-scope-writer-join-hidden")
        seed_mapping(make_interface(joining, "Gi2/0/6", iface_type="1000base-t"), SERVER_KEY, own=7140)
        _seed(device, [("198.18.140.10", 24, 7140, "eth6")])
        client.force_login(_reader("ip-scope-writer-join", owner_view={"pk": device.pk}))
        real_lock = SyncIPAddressesView._lock_interface_owner_scope
        commits = []

        with second_connection() as other:

            def lock_after_a_concurrent_join(self, *args, **kwargs):
                if not commits:
                    commit_row_change(other, Device, joining.pk, {"virtual_chassis_id": chassis.pk, "vc_position": 2})
                    commits.append(joining.pk)
                return real_lock(self, *args, **kwargs)

            monkeypatch.setattr(SyncIPAddressesView, "_lock_interface_owner_scope", lock_after_a_concurrent_join)
            response = _sync(client, device, ["198.18.140.10/24"])

        assert commits == [joining.pk]
        assert joining.name not in response.content.decode()
        assert not IPAddress.objects.filter(address="198.18.140.10/24").exists()

    def test_a_confirmation_signed_before_the_address_was_hidden_is_refused(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1, eth2) = _device("ip-scope-writer-force", "eth1", "eth2")
        seed_mapping(eth1, SERVER_KEY, own=7114)
        ip = make_ip("198.18.114.10/24", assigned_object=eth2)
        _seed(device, [("198.18.114.10", 24, 7114, "eth1")])
        user = _reader("ip-scope-writer-force", ip_view=None)
        client.force_login(user)
        (intent,) = re.findall(
            r'name="conflict_intent" value="([^"]*)"', _sync(client, device, ["198.18.114.10/24"]).content.decode()
        )
        _hide_ip_again(user, {"status": HIDDEN_STATUS})

        _sync(client, device, [], conflict_intent=intent, force_conflict="198.18.114.10/24")

        ip.refresh_from_db()
        assert ip.assigned_object_id == eth2.pk

    def test_a_forged_hidden_vrf_never_writes_to_global(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-writer-forged-vrf", "eth1")
        seed_mapping(eth1, SERVER_KEY, own=7119)
        secret = VRF.objects.create(name="Forged VRF")
        _seed(device, [("198.18.119.10", 24, 7119, "eth1")])
        user = _reader("ip-scope-writer-forged-vrf", ip_view=None)
        (vrf_grant,) = ObjectPermission.objects.filter(users=user, actions=["view"], object_types__model="vrf")
        vrf_grant.constraints = {"name": "Visible VRF"}
        vrf_grant.save()
        client.force_login(user)

        choice = _choose(client, device, "198.18.119.10/24", str(secret.pk))
        written = _write(device, user, {"198.18.119.10/24": secret.pk})

        assert choice.status_code == 404
        assert not IPAddress.objects.filter(address="198.18.119.10/24").exists()
        assert secret.name not in choice.content.decode()
        assert not any(secret.name in message for message in written.messages)

    @pytest.mark.parametrize("constrained", ["view", "add", "add-after-primary"])
    def test_a_create_outside_the_scope_rolls_back_with_the_primary_ip(self, client, settings, constrained):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device(f"ip-scope-writer-create-{constrained}", "eth1")
        _seed(device, [("198.18.115.10", 24, 7115, "eth1")], management_ip="198.18.115.10")
        user = make_user_with_perms(
            f"ip-scope-writer-create-{constrained}-user",
            [("view", Device), ("change", Device), ("view", Interface)],
        )
        # A view or a change grant shows an address, so the view case constrains both.
        for action in ("view", "change"):
            user = grant(
                user, action, IPAddress, constraints={"status": HIDDEN_STATUS} if constrained == "view" else None
            )
        # The last case may add an address only on a device that has no primary IPv4, so the Primary IP refuses it.
        add_scope = {
            "add": {"status": HIDDEN_STATUS},
            "add-after-primary": {"interface__device__primary_ip4__isnull": True},
        }.get(constrained)
        user = grant(user, "add", IPAddress, constraints=add_scope)
        client.force_login(user)

        _sync(client, device, ["198.18.115.10/24"], **{"set-primary-ip-toggle": "on"})

        assert not IPAddress.objects.filter(address="198.18.115.10/24").exists()
        device.refresh_from_db()
        assert device.primary_ip4_id is None

    @pytest.mark.parametrize("scope", ["device__primary_ip4__isnull", "ip_addresses__isnull"])
    @pytest.mark.parametrize("constrained", ["add", "change", None])
    def test_a_new_interface_that_a_later_write_moves_out_of_the_scope_rolls_back(
        self, client, settings, constrained, scope
    ):
        """The second row finds the interface that the first row created, and its address becomes the primary IP."""
        _servers(settings, SERVER_KEY)
        device, _interfaces = _device("ip-scope-new-interface")
        addresses = ["198.18.116.9", "198.18.116.10"]
        port = {"port_id": 7116, "ifName": "eth1", "ifDescr": "eth1", "ifType": "ethernetCsmacd", "ifSpeed": 10**9}
        seed_ip_snapshot(
            device,
            [ip_address_row(address, 7116, 24) for address in addresses],
            [port],
            device={"ip": addresses[1]},
            server_key=SERVER_KEY,
        )
        user = make_user_with_perms(
            "ip-scope-new-interface-user",
            [("view", Device), ("change", Device), ("view", Interface), ("add", IPAddress), ("change", IPAddress)],
        )
        for action in ("add", "change"):
            user = grant(user, action, Interface, constraints={scope: True} if action == constrained else None)
        client.force_login(user)

        _sync(
            client,
            device,
            [f"{address}/24" for address in addresses],
            **{"set-primary-ip-toggle": "on", "create-missing-interfaces-toggle": "on"},
        )

        # The row that breaks the scope writes nothing: the row of the primary IP, or each row.
        written = {None: 2, "device__primary_ip4__isnull": 1, "ip_addresses__isnull": 0}[constrained and scope]
        assert IPAddress.objects.filter(address__in=[f"{address}/24" for address in addresses]).count() == written
        assert Interface.objects.filter(device=device).count() == min(written, 1)
        device.refresh_from_db()
        assert (device.primary_ip4_id is not None) is (constrained is None)

    @pytest.mark.parametrize(
        ("constraints", "primary_set"), [({"interface__device__primary_ip4__isnull": True}, False), (None, True)]
    )
    def test_the_primary_ip_of_a_later_row_keeps_an_earlier_address_in_the_add_scope(
        self, client, settings, constraints, primary_set
    ):
        """The first row creates an address, and the second row makes an assigned address the primary IP."""
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-later-primary", "eth1")
        make_ip("198.18.117.10/24", assigned_object=eth1)
        _seed(
            device,
            [("198.18.117.9", 24, 7117, "eth1"), ("198.18.117.10", 24, 7117, "eth1")],
            management_ip="198.18.117.10",
        )
        user = make_user_with_perms(
            "ip-scope-later-primary-user",
            [("view", Device), ("change", Device), ("view", Interface), ("change", IPAddress)],
        )
        client.force_login(grant(user, "add", IPAddress, constraints=constraints))

        _sync(client, device, ["198.18.117.9/24", "198.18.117.10/24"], **{"set-primary-ip-toggle": "on"})

        # The later row is the one that breaks the scope, so only that row is rolled back.
        assert IPAddress.objects.filter(address="198.18.117.9/24").count() == 1
        device.refresh_from_db()
        assert (device.primary_ip4_id is not None) is primary_set

    def test_an_interface_that_the_create_finds_on_a_member_needs_no_add_grant(self, client, settings):
        """Two members hold the name, so the row resolves no interface; the port position then names member 2."""
        from netbox_librenms_plugin.tests.conftest import make_virtual_chassis_members

        _servers(settings, SERVER_KEY)
        _vc, members = make_virtual_chassis_members("ip-scope-found-member", count=3)
        page = seed_mapping(members[0], SERVER_KEY, own=42)
        found = make_interface(members[1], "Ethernet2/1", iface_type="1000base-t")
        make_interface(members[2], "Ethernet2/1", iface_type="1000base-t")
        port = {
            "port_id": 7118,
            "ifName": "Ethernet2/1",
            "ifDescr": "Ethernet2/1",
            "ifType": "ethernetCsmacd",
            "ifSpeed": 10**9,
        }
        seed_ip_snapshot(
            page, [ip_address_row("198.18.118.10", 7118, 24)], [port], device={"ip": ""}, server_key=SERVER_KEY
        )
        user = make_user_with_perms(
            "ip-scope-found-member-user",
            [("view", Device), ("view", Interface), ("change", Interface), ("add", IPAddress), ("change", IPAddress)],
        )
        client.force_login(grant(user, "add", Interface, constraints={"device_id": page.pk}))

        _sync(client, page, ["198.18.118.10/24"], **{"create-missing-interfaces-toggle": "on"})

        assert IPAddress.objects.get(address="198.18.118.10/24").assigned_object == found

    def test_a_confirmed_vrf_move_out_of_the_view_scope_rolls_back(self, client, settings):
        _servers(settings, SERVER_KEY)
        device, (eth1,) = _device("ip-scope-writer-move", "eth1")
        seen_vrf = VRF.objects.create(name="Seen VRF")
        other_vrf = VRF.objects.create(name="Other VRF")
        ip = make_ip("198.18.116.10/24", assigned_object=eth1)
        ip.vrf = seen_vrf
        ip.save()
        _seed(device, [("198.18.116.10", 24, 7116, "eth1")])
        client.force_login(_reader("ip-scope-writer-move", ip_view={"vrf": seen_vrf.pk}))
        row_vrf = {"198.18.116.10/24": str(other_vrf.pk)}
        (intent,) = re.findall(
            r'name="conflict_intent" value="([^"]*)"',
            _sync(client, device, ["198.18.116.10/24"], vrfs=row_vrf).content.decode(),
        )

        _sync(client, device, [], conflict_intent=intent, force_conflict="198.18.116.10/24")

        ip.refresh_from_db()
        assert ip.vrf_id == seen_vrf.pk


# =============================================================================
# A virtual machine subject
# =============================================================================


class TestAVirtualMachineSubject:
    @staticmethod
    def _vm(tag):
        vm = make_vm(tag)
        seed_mapping(vm, SERVER_KEY, own=42)
        eth0 = VMInterface.objects.create(virtual_machine=vm, name="eth0")
        hidden = make_ip("198.18.117.10/24", assigned_object=eth0, status=HIDDEN_STATUS)
        _seed(vm, [("198.18.117.10", 24, 7117, "eth0")], management_ip="198.18.117.10")
        return vm, hidden

    def _client(self, client, settings, tag):
        _servers(settings, SERVER_KEY)
        self.user = grant(_reader(tag, owner=VirtualMachine, interface=VMInterface), "change", VirtualMachine)
        client.force_login(self.user)
        return client

    def test_the_table_and_the_row_read_block_a_hidden_address(self, client, settings):
        vm, hidden = self._vm("ip-scope-vm-render")
        client = self._client(client, settings, "ip-scope-vm-render")

        html = _fragment(client, vm)
        row = read_ip_row(client, vm, "198.18.117.10/24")

        assert hidden.get_absolute_url() not in html
        assert not _selectable(_rows(html)["198.18.117.10/24"])
        assert row.selectable is False
        assert hidden.get_absolute_url() not in row.html

    def test_the_sync_never_sets_a_hidden_primary_ip(self, client, settings):
        vm, _hidden = self._vm("ip-scope-vm-sync")
        client = self._client(client, settings, "ip-scope-vm-sync")

        assert not _offered(client, vm, "198.18.117.10/24")
        _write(vm, self.user, {"198.18.117.10/24": None}, **{"set-primary-ip-toggle": "on"})

        vm.refresh_from_db()
        assert vm.primary_ip4_id is None


# =============================================================================
# The migration card
# =============================================================================


@pytest.mark.parametrize("hidden_by", ["address", "interface", "vrf"])
def test_the_migration_card_lists_only_visible_addresses_on_visible_interfaces(client, settings, hidden_by):
    _servers(settings, SERVER_KEY)
    donor, (eth1, eth2) = _device(f"ip-scope-move-{hidden_by}", "eth1", "eth2")
    winner = make_device(f"ip-scope-move-winner-{hidden_by}")
    seed_mapping(donor, SERVER_KEY, migrated_to=winner.pk)
    shown = make_ip("198.18.118.10/24", assigned_object=eth1)
    hidden = make_ip(
        "198.18.118.20/24", assigned_object=eth2, status=HIDDEN_STATUS if hidden_by == "address" else "active"
    )
    interface_view = {"name": "eth1"} if hidden_by == "interface" else None
    user = _reader(f"ip-scope-move-{hidden_by}", interface_view=interface_view)
    if hidden_by == "vrf":
        # The address is visible, but the IP assessment blocks it in a VRF that the user cannot view.
        hidden.vrf = VRF.objects.create(name="Secret move VRF")
        hidden.save()
        (vrf_grant,) = ObjectPermission.objects.filter(users=user, actions=["view"], object_types__model="vrf")
        vrf_grant.constraints = {"name": "Visible VRF"}
        vrf_grant.save()
    client.force_login(user)

    response = client.get(
        reverse("plugins:netbox_librenms_plugin:device_librenms_sync", kwargs={"pk": donor.pk}),
        {"server_key": SERVER_KEY, "tab": "ipaddresses"},
    )

    assert response.status_code == 200
    html = response.content.decode()
    card = html.partition('id="librenms-ipaddress-migrate-table"')[2]
    assert str(shown.address) in card
    assert "198.18.118.20" not in html
    assert reverse("plugins:netbox_librenms_plugin:ipaddress_move_to_winner", args=[hidden.pk]) not in html
