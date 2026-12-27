"""802.1Q mode follows the reported ifTrunk, and LAG VLAN data fills holes in both directions.

The mode was inferred from the VLAN lists alone, so a trunk carrying one untagged VLAN and no
tagged VLANs was written as ``access`` even though LibreNMS reported ``ifTrunk = dot1Q``. The
cascade is fill-only: a row that carries its own VLAN data is never rewritten, which keeps the
rule vendor-neutral (Juniper reports VLANs on the aggregate, other platforms on the members).
"""

import pytest
from ipam.models import VLAN

from netbox_librenms_plugin.interface_apply import apply_rows
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_interface,
    make_superuser,
    plan_row,
    stamp_row_plan,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    post_interface_sync,
    seed_ports,
    shown_vlan_choices,
    sync_port,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_vlans
from netbox_librenms_plugin.utils import apply_lag_vlan_fill


@pytest.fixture
def sync(client, settings):
    """Return a function that syncs one row of a device, with the VLAN scopes that its tab shows."""
    configure_default_librenms_server(settings)
    client.force_login(make_superuser("vlan-mode-user"))

    def post(interface, vlan_fields):
        seed_ports(interface.device, [sync_port(10, interface.name, **vlan_fields)])
        choices = shown_vlan_choices(client, interface.device)
        post_interface_sync(client, interface.device, [10], htmx=False, exclude_columns=("mac_address",), extra=choices)
        interface.refresh_from_db()
        tagged = sorted(interface.tagged_vlans.values_list("vid", flat=True))
        return interface.mode, interface.untagged_vlan and interface.untagged_vlan.vid, tagged

    return post


def _interface(tag, vids):
    """Return an interface on a linked device, and a global VLAN for each VID."""
    interface = make_interface(seed_mapping(make_device(f"vlan-mode-{tag}"), "default", own=501), "eth0")
    vlans = [VLAN.objects.create(vid=vid, name=f"VLAN-MODE-{tag}-{vid}") for vid in vids]
    return interface, vlans


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("reported", "written"),
    [
        pytest.param(
            port_vlans("tagged", 100, []), ("tagged", 100, []), id="a trunk with one untagged VLAN stays a trunk"
        ),
        pytest.param(port_vlans("access", 100, []), ("access", 100, []), id="an access port stays access"),
        pytest.param(
            port_vlans("access", 100, [200]), ("tagged", 100, [200]), id="a tagged VLAN makes the port tagged"
        ),
        pytest.param(port_vlans("tagged", None, [100, 200]), ("tagged", None, [100, 200]), id="tagged VLANs only"),
        pytest.param(port_vlans(None, 100), ("access", 100, []), id="no mode and an untagged VLAN is an access port"),
        pytest.param(port_vlans(None, None, [100]), ("tagged", None, [100]), id="no mode and a tagged VLAN is a trunk"),
        pytest.param(port_vlans(), (None, None, []), id="no VLAN clears the mode and the VLANs"),
    ],
)
def test_a_sync_writes_the_mode_and_the_vlans_that_the_row_reports(sync, reported, written):
    """NetBox stores "no mode" as NULL; an empty string would report a change at every sync."""
    interface, vlans = _interface("reported", [100, 200])
    interface.mode, interface.untagged_vlan = "access", vlans[1]
    interface.save()

    assert sync(interface, reported) == written


@pytest.mark.django_db
def test_a_sync_clears_the_tagged_vlans_of_an_access_port_that_it_does_not_save(sync):
    """NetBox clears tagged VLANs only in save(), and this row has no other change."""
    interface, (untagged, stale) = _interface("stale-tagged", [100, 200])
    sync(interface, port_vlans("access", 100, []))
    interface.tagged_vlans.set([stale])

    assert sync(interface, port_vlans("access", 100, [])) == ("access", untagged.vid, [])


def _port(port_id, name, **overrides):
    port = {
        "port_id": port_id,
        "ifName": name,
        "ifDescr": name,
        "ifType": None,
        "ifSpeed": None,
        "mode": None,
        "untagged_vlan": None,
        "tagged_vlans": [],
    }
    port.update(overrides)
    return port


class TestFillOnlyLagVlanCascade:
    """Both directions, hole-filling only, so the rule cannot overwrite correct data."""

    @staticmethod
    def _apply(ports, lag_members):
        apply_lag_vlan_fill(ports, lag_members, interface_name_field="ifName")
        return {port["port_id"]: port for port in ports}

    def test_a_member_with_no_vlans_inherits_from_its_aggregate(self):
        """The Juniper shape: LibreNMS reports the VLANs on ae0 only."""
        ports = [
            _port(1, "ae0", mode="tagged", untagged_vlan=10, tagged_vlans=[20, 30]),
            _port(2, "ge-0/0/0"),
        ]

        rows = self._apply(ports, {2: 1})

        assert rows[2]["untagged_vlan"] == 10
        assert rows[2]["tagged_vlans"] == [20, 30]
        assert rows[2]["mode"] == "tagged"
        assert rows[2]["vlan_inherited_from"] == "ae0"

    def test_a_member_with_its_own_vlans_is_left_alone(self):
        """Fill-only: the cascade must never overwrite what LibreNMS reported for the row."""
        ports = [
            _port(1, "ae0", mode="tagged", untagged_vlan=10, tagged_vlans=[20]),
            _port(2, "ge-0/0/0", mode="access", untagged_vlan=99, tagged_vlans=[]),
        ]

        rows = self._apply(ports, {2: 1})

        assert rows[2]["untagged_vlan"] == 99
        assert rows[2]["tagged_vlans"] == []
        assert rows[2]["mode"] == "access"
        assert "vlan_inherited_from" not in rows[2]

    def test_an_aggregate_with_no_vlans_takes_the_set_its_members_agree_on(self):
        """The switch shape: LibreNMS reports the VLANs on the member ports."""
        ports = [
            _port(1, "Port-channel1"),
            _port(2, "Gi1/0/1", mode="tagged", untagged_vlan=10, tagged_vlans=[20, 30]),
            _port(3, "Gi1/0/2", mode="tagged", untagged_vlan=10, tagged_vlans=[30, 20]),
        ]

        rows = self._apply(ports, {2: 1, 3: 1})

        assert rows[1]["untagged_vlan"] == 10
        assert rows[1]["tagged_vlans"] == [20, 30]
        assert rows[1]["mode"] == "tagged"
        assert rows[1]["vlan_inherited_from"] == "Gi1/0/1"

    def test_members_that_disagree_leave_the_aggregate_empty(self):
        """Rolling up a set the members do not share would invent data."""
        ports = [
            _port(1, "Port-channel1"),
            _port(2, "Gi1/0/1", mode="access", untagged_vlan=10, tagged_vlans=[]),
            _port(3, "Gi1/0/2", mode="access", untagged_vlan=20, tagged_vlans=[]),
        ]

        rows = self._apply(ports, {2: 1, 3: 1})

        assert rows[1]["untagged_vlan"] is None
        assert rows[1]["tagged_vlans"] == []
        assert "vlan_inherited_from" not in rows[1]

    def test_a_member_without_vlans_blocks_the_roll_up(self):
        """ "All members agree" cannot be satisfied by the subset that happens to have data."""
        ports = [
            _port(1, "Port-channel1"),
            _port(2, "Gi1/0/1", mode="access", untagged_vlan=10, tagged_vlans=[]),
            _port(3, "Gi1/0/2"),
        ]

        rows = self._apply(ports, {2: 1, 3: 1})

        assert rows[1]["untagged_vlan"] is None
        assert "vlan_inherited_from" not in rows[1]

    def test_a_filled_member_does_not_then_feed_a_roll_up(self):
        """Both directions read the original state, so a fill can never cascade onwards."""
        ports = [
            _port(1, "ae0", mode="tagged", untagged_vlan=10, tagged_vlans=[20]),
            _port(2, "ge-0/0/0"),
            _port(3, "ae1"),
        ]

        rows = self._apply(ports, {2: 1, 3: 2})

        assert rows[2]["vlan_inherited_from"] == "ae0"
        assert rows[3]["untagged_vlan"] is None
        assert "vlan_inherited_from" not in rows[3]

    def test_an_aggregate_outside_the_port_list_is_ignored(self):
        """A port_stack edge can name a port the snapshot does not contain."""
        ports = [_port(2, "ge-0/0/0")]

        rows = self._apply(ports, {2: 999})

        assert rows[2]["untagged_vlan"] is None
        assert "vlan_inherited_from" not in rows[2]

    def test_no_relationships_changes_nothing(self):
        """The common case must not pay for the cascade."""
        ports = [_port(1, "eth0", mode="access", untagged_vlan=10)]

        rows = self._apply(ports, {})

        assert rows[1]["untagged_vlan"] == 10
        assert "vlan_inherited_from" not in rows[1]


@pytest.mark.django_db
class TestInheritedVlansAreMarkedInTheTable:
    """An inherited value must never read as something LibreNMS reported for the row."""

    @staticmethod
    def _table():
        from netbox_librenms_plugin.tables.interfaces import LibreNMSInterfaceTable

        return LibreNMSInterfaceTable(data=[], device=None, interface_name_field="ifName", server_key="default")

    def test_an_inherited_row_names_its_donor(self):
        rendered = str(
            self._table().render_vlans(
                None,
                stamp_row_plan(
                    {
                        "port_id": 2,
                        "ifName": "ge-0/0/0",
                        "untagged_vlan": 10,
                        "tagged_vlans": [20],
                        "vlan_inherited_from": "ae0",
                        "sync_target_resolvable": False,
                    }
                ),
            )
        )

        assert "Inherited from ae0" in rendered

    def test_a_reported_row_carries_no_badge(self):
        rendered = str(
            self._table().render_vlans(
                None,
                stamp_row_plan(
                    {
                        "port_id": 2,
                        "ifName": "ge-0/0/0",
                        "untagged_vlan": 10,
                        "tagged_vlans": [20],
                        "sync_target_resolvable": False,
                    }
                ),
            )
        )

        assert "Inherited from" not in rendered


@pytest.mark.django_db
@pytest.mark.parametrize(
    "modes, tagged, expected_mode",
    [
        (("access", "tagged"), [], None),
        (("tagged", "access"), [], None),
        ((None, "access"), [], "access"),
        (("access", "tagged"), [200], "tagged"),
        (("tagged", "access"), [200], "tagged"),
        (("tagged", "tagged"), [], "tagged"),
    ],
)
def test_lag_vlan_rollup_agrees_with_the_database_writer(modes, tagged, expected_mode):
    aggregate, vlans = _interface("effective-rollup", [100, 200])
    aggregate.type = "lag"
    aggregate.save()
    device = aggregate.device
    members = [make_interface(device, f"Ethernet{index}") for index in (1, 2)]
    rows = [
        _port(1, aggregate.name),
        _port(2, members[0].name, mode=modes[0], untagged_vlan=100, tagged_vlans=tagged),
        _port(3, members[1].name, mode=modes[1], untagged_vlan=100, tagged_vlans=tagged),
    ]
    apply_lag_vlan_fill(rows, {2: 1, 3: 1})
    for interface, row in zip([aggregate, *members], rows, strict=True):
        state, plan = plan_row(row, netbox_interface=interface, vlans=vlans)
        apply_rows([plan], state, excluded=())
        interface.refresh_from_db()
    assert aggregate.mode == expected_mode
    assert aggregate.untagged_vlan_id == (vlans[0].pk if expected_mode else None)
    assert list(aggregate.tagged_vlans.values_list("vid", flat=True)) == tagged
    if expected_mode:
        assert all(member.mode == aggregate.mode for member in members)
        assert rows[0]["vlan_inherited_from"] == members[0].name
    else:
        assert {member.mode for member in members} == {"access", "tagged"}
        assert "vlan_inherited_from" not in rows[0]


@pytest.mark.django_db
@pytest.mark.parametrize("requested_vid, expected_vid", [(999, 100), (200, 200), (None, None)])
def test_vlan_sync_preserves_an_existing_assignment_when_the_requested_vid_is_missing(
    sync, requested_vid, expected_vid
):
    interface, vlans = _interface("unresolved-untagged", [100, 200])
    interface.mode, interface.untagged_vlan = "access", vlans[0]
    interface.save()

    fields = port_vlans("access", requested_vid) if requested_vid is not None else port_vlans()

    assert sync(interface, fields)[1] == expected_vid
