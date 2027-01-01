"""The interface row plan: one assessed snapshot, one NetBox state read from the database, and what a sync does with each row."""

from dataclasses import replace

import pytest
from dcim.models import Device, Interface
from ipam.models import VLAN, VLANGroup

from netbox_librenms_plugin.assessment.interfaces import (
    BOUND_ELSEWHERE_REASON,
    DUPLICATE_NAME_REASON,
    HOST_INTERFACE_NAME_REASON,
    NO_RELATION,
    TARGET_UNAVAILABLE_REASON,
    UNSAFE_MATCH_REASON,
    LinkWrite,
    NameOutcome,
    RelationOutcome,
    link_writes,
    row_notes,
    row_write,
)
from netbox_librenms_plugin.assessment.vlans import GLOBAL, VLANState, scope_choice
from netbox_librenms_plugin.models import InterfaceTypeMapping
from netbox_librenms_plugin.tests.conftest import (
    make_device,
    make_interface,
    make_virtual_chassis_members,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    SERVER_KEY,
    bound_interface,
    plan_device_rows,
    sync_port,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import port_pair, port_vlans
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms

pytestmark = pytest.mark.django_db
LAG_TYPE = "ieee8023adLag"


def _device(name):
    return seed_mapping(make_device(name), SERVER_KEY, own=501)


def _user(username, view=None, change=None):
    """Return a user who may view every Device, and view and change the interfaces of the given scopes."""
    user = make_user_with_perms(username, [("view", Device)])
    user = grant(user, "view", Interface, constraints=view)
    return grant(user, "change", Interface, constraints=change)


def _plan(subject, ports, **kwargs):
    """Return only the plans of :func:`plan_device_rows`."""
    return plan_device_rows(subject, ports, **kwargs)[1]


class TestTheInterfaceOfARow:
    def test_a_port_that_no_interface_has_is_created(self):
        device = _device("plan-create")
        plan = _plan(device, [sync_port(1, "eth1", alias="uplink")])[1]

        assert plan.operation.assumptions.target is None
        assert plan.operation.choices.pk == device.pk
        assert plan.effects.name == NameOutcome("create", "eth1")
        assert (plan.effects.type, plan.effects.speed, plan.effects.description) == ("other", 1_000_000, "uplink")

    def test_a_port_without_a_name_that_netbox_can_store_creates_nothing(self):
        plan = _plan(_device("plan-create-long"), [sync_port(1, "x" * 65)])[1]

        assert plan.operation is None
        assert plan.refusal_for({"name"}) == plan.refusal

    def test_a_bound_row_without_a_storable_name_is_refused_only_while_the_name_is_written(self):
        device = _device("plan-bound-long")
        interface = bound_interface(device, "eth1", 1)
        plan = _plan(device, [sync_port(1, "x" * 65)])[1]

        assert plan.interface == interface
        assert plan.refusal_for(()) is not None
        assert plan.refusal_for({"name"}) is None

    @pytest.mark.parametrize("held_by", ["another device", "two interfaces", "a namesake of another port"])
    def test_a_port_or_name_that_another_interface_holds_is_refused(self, held_by):
        device, other = _device("plan-held"), _device("plan-held-other")
        if held_by == "another device":
            bound_interface(other, "eth1", 1)
            expected = BOUND_ELSEWHERE_REASON
        elif held_by == "two interfaces":
            bound_interface(device, "twin-a", 1)
            bound_interface(device, "twin-b", 1)
            expected = UNSAFE_MATCH_REASON
        else:
            bound_interface(device, "eth1", 9)
            expected = "reported name belongs to a different LibreNMS port 9"

        plan = _plan(device, [sync_port(1, "eth1")])[1]

        assert (plan.operation, plan.interface, plan.refusal) == (None, None, expected)

    def test_an_unbound_interface_is_not_matched_with_two_rows_of_its_name(self):
        """The name does not say which of the two ports the interface is."""
        device = _device("plan-twin-names")
        make_interface(device, "eth1")
        plans = _plan(device, [sync_port(1, "eth1"), sync_port(2, "eth1")])

        assert [plans[port].refusal for port in (1, 2)] == [DUPLICATE_NAME_REASON] * 2

    def test_two_rows_without_a_member_do_not_show_the_interface_of_the_page_device_with_their_name(self):
        _chassis, (page, _member) = make_virtual_chassis_members("plan-ownerless-twins")
        seed_mapping(page, SERVER_KEY, own=501)
        make_interface(page, "Loopback0")
        ports = [sync_port(port, "Loopback0", if_type="softwareLoopback") for port in (1, 2)]

        plans = _plan(page, ports)
        alone = _plan(page, ports[:1])[1]

        assert [(plans[port].owner, plans[port].interface) for port in (1, 2)] == [(None, None)] * 2
        assert alone.owner is None and alone.interface.name == "Loopback0"

    def test_a_controller_row_does_not_take_a_host_interface_by_its_name(self):
        device = seed_mapping(make_device("plan-oob-name"), SERVER_KEY, own=501, oob=502, oob_type="idrac")
        make_interface(device, "bmc0")
        plan = _plan(device, [], oob_ports=[sync_port(1, "bmc0")])[1]

        assert (plan.operation, plan.interface, plan.refusal) == (None, None, HOST_INTERFACE_NAME_REASON)


class TestNames:
    def test_a_bound_row_keeps_its_name_while_another_interface_holds_the_reported_one(self):
        """All rows are planned against one state, so a name that another row frees is still taken."""
        device = _device("plan-freed")
        bound_interface(device, "eth-a", 1)
        bound_interface(device, "eth-b", 2)
        plans = _plan(device, [sync_port(2, "eth-c"), sync_port(1, "eth-b"), sync_port(3, "eth-a")])

        assert plans[2].effects.name == NameOutcome("rename", "eth-c")
        assert plans[1].effects.name == NameOutcome("keep", "eth-a")
        assert plans[1].kept_name.reported == "eth-b"
        assert plans[3].operation is None

    def test_an_excluded_name_removes_a_rename_and_not_the_name_of_a_create(self):
        device = _device("plan-name-excluded")
        bound_interface(device, "old", 1)
        plans = _plan(device, [sync_port(1, "new"), sync_port(2, "eth2")])

        assert "name" not in row_write(plans[1], {"name"}).columns
        assert row_write(plans[2], {"name"}).columns["name"] == "eth2"


def _chassis(tag):
    """Return the two members of a chassis whose first member is linked to LibreNMS."""
    _virtual_chassis, (first, second) = make_virtual_chassis_members(tag)
    return seed_mapping(first, SERVER_KEY, own=501), second


class TestOwners:
    def test_the_chosen_member_wins_over_the_member_that_the_name_gives(self):
        first, second = _chassis("plan-member")
        ports = [sync_port(1, "Ethernet1/1"), sync_port(2, "Ethernet2/1"), sync_port(3, "mgmt0", if_type="other")]
        plans = _plan(first, ports, members={1: (str(second.pk),)})

        assert [plans[port].owner for port in (1, 2, 3)] == [second, second, None]
        assert plans[3].operation is None
        assert plans[3].decision is None

    def test_a_chosen_device_outside_the_chassis_and_two_members_are_refused(self):
        first, second = _chassis("plan-bad-member")
        ports = [sync_port(1, "Ethernet1/1"), sync_port(2, "Ethernet2/1")]
        outside = _device("plan-bad-member-outside")
        plans = _plan(first, ports, members={1: (str(outside.pk),), 2: (str(first.pk), str(second.pk))})

        assert plans[1].refusal == TARGET_UNAVAILABLE_REASON
        assert plans[2].refusal is not None
        assert plans[1].owner is plans[2].owner is None

    def test_a_row_of_a_member_that_the_user_may_not_view_stays_with_it(self):
        first, second = _chassis("plan-hidden-member")
        bound_interface(second, "Ethernet2/1", 2)
        user = make_user_with_perms("plan-hidden-member-user", [("view", Interface), ("change", Interface)])
        user = grant(user, "view", Device, constraints={"pk": first.pk})
        plan = _plan(first, [sync_port(2, "Ethernet2/1")], user=user)[2]

        assert (plan.owner, plan.owner_withheld, plan.operation) == (second, True, None)
        assert plan.refusal == TARGET_UNAVAILABLE_REASON


class TestRelations:
    def _lag(self, device, user=None, **aggregate):
        ports = [sync_port(1, "eth1"), sync_port(100, "Po1", if_type=LAG_TYPE, **aggregate)]
        return _plan(device, ports, port_stack=[port_pair(1, 100)], user=user)

    def test_a_link_to_an_interface_that_does_not_exist_names_the_port_that_creates_it(self):
        plans = self._lag(_device("plan-lag-create"))

        assert plans[1].effects.lag == RelationOutcome(port_id=100, promotes_as_is=True)
        assert plans[100].effects.lag == NO_RELATION

    def test_a_link_to_an_existing_interface_names_the_type_change_that_it_needs(self):
        device = _device("plan-lag-promote")
        aggregate = bound_interface(device, "Po1", 100, iface_type="1000base-t")

        assert self._lag(device)[1].effects.lag == RelationOutcome(
            port_id=100, target=aggregate.pk, promotes_as_is=True
        )

        Interface.objects.filter(pk=aggregate.pk).update(type="lag")
        assert self._lag(device)[1].effects.lag == RelationOutcome(port_id=100, target=aggregate.pk)

    def test_a_link_changes_no_aggregate_whose_row_the_sync_does_not_write(self):
        """The page and the writer read the same rule: the page says it before the sync."""
        device = _device("plan-lag-alone")
        aggregate = bound_interface(device, "Po1", 100, iface_type="1000base-t")
        plan = self._lag(device)[1]

        for rows in ({1: True}, {1: True, 100: False}):
            assert link_writes(plan, (), rows)["lag"].refusal is not None
        assert link_writes(plan, (), {1: True, 100: True})["lag"] == LinkWrite(port_id=100, target=aggregate.pk)
        assert "Po1" in row_notes(plan, ()).links["lag"]

        Interface.objects.filter(pk=aggregate.pk).update(type="lag")
        plan = self._lag(device)[1]
        assert link_writes(plan, (), {1: True})["lag"] == LinkWrite(port_id=100, target=aggregate.pk)
        assert row_notes(plan, ()).links["lag"] == ""

    def test_no_link_is_offered_when_the_user_may_not_change_the_type_of_the_aggregate(self):
        device = _device("plan-lag-permission")
        bound_interface(device, "Po1", 100, iface_type="1000base-t")
        user = _user("plan-lag-permission-user", change={"name__startswith": "eth"})
        plan = self._lag(device, user=user)[1]

        link = link_writes(plan, (), {1: True})["lag"]
        assert "Po1" in plan.link_refusal("lag", link.refusal)

    def test_no_link_is_offered_when_a_rule_gives_the_aggregate_another_type(self):
        device = _device("plan-lag-rule")
        InterfaceTypeMapping.objects.create(name_pattern="^Po1$", netbox_type="1000base-t")
        plan = self._lag(device)[1]

        assert link_writes(plan, (), {1: True})["lag"].refusal is not None

    def test_an_excluded_type_withholds_only_the_link_that_needs_it(self):
        device = _device("plan-type-excluded")
        bound_interface(device, "Po1", 100, iface_type="1000base-t")
        bound_interface(device, "eth2", 2, iface_type="1000base-t")
        ports = [
            sync_port(1, "eth1"),
            sync_port(100, "Po1", if_type=LAG_TYPE),
            sync_port(2, "eth2"),
            sync_port(3, "eth2.10", if_type="l2vlan"),
        ]
        bound_interface(device, "eth2.10", 3, iface_type="virtual")
        plans = _plan(device, ports, port_stack=[port_pair(1, 100)])

        assert link_writes(plans[1], {"type"}, {1: True})["lag"].refusal == "aggregate type is excluded"
        assert link_writes(plans[3], {"type"}, {3: True})["parent"].refusal is None
        assert "type" not in row_write(plans[3], {"type"}).columns


class TestVLANs:
    def test_the_four_states_of_a_vid_stay_apart(self):
        """A group choice, a Global choice, an ambiguous VID and a missing VLAN never turn into each other."""
        device = _device("plan-vlan-states")
        groups = [VLANGroup.objects.create(name=f"plan-{index}", slug=f"plan-{index}") for index in (1, 2)]
        in_group = [VLAN.objects.create(vid=10, name=f"ten-{group.pk}", group=group) for group in groups]
        everywhere = VLAN.objects.create(vid=10, name="ten-global")
        ports = [sync_port(1, "eth1", **port_vlans("tagged", 10, [20]))]

        def outcome(**choices):
            vlans = _plan(device, ports, **choices)[1].vlans
            return vlans.untagged.resolution.state, vlans.untagged.vlan, vlans.tagged[0].resolution.state

        missing = VLANState.MISSING
        assert outcome() == (VLANState.AMBIGUOUS, None, missing)
        assert outcome(vlans={1: {10: GLOBAL, 20: GLOBAL}}) == (VLANState.RESOLVED, everywhere, missing)
        chosen = {10: scope_choice(groups[0].pk), 20: scope_choice(groups[0].pk)}
        assert outcome(vlans={1: chosen}) == (VLANState.RESOLVED, in_group[0], missing)
        assert outcome(vlans={1: {}}) == (VLANState.AMBIGUOUS, None, VLANState.AMBIGUOUS)
        assert outcome(vlans_for_all={10: GLOBAL}) == (VLANState.RESOLVED, everywhere, missing)
        assert outcome(vlans={1: {10: scope_choice(999_999), 20: GLOBAL}}) == (
            VLANState.UNAVAILABLE,
            None,
            missing,
        )

    def test_a_scope_that_is_not_fully_viewable_writes_no_vlan(self):
        """The port has no VLAN, and a write would clear the one that the user cannot see."""
        device = _device("plan-vlan-hidden")
        VLAN.objects.create(vid=10, name="hidden")
        plan = _plan(device, [sync_port(1, "eth1")], user=_user("plan-vlan-hidden-user"))[1]

        assert plan.vlan_scope_incomplete
        assert plan.effects.vlans is None
        assert row_write(plan, ()).vlans is None

    def test_a_trunk_with_every_vid_is_planned_with_one_digest(self):
        device = _device("plan-vlan-trunk")
        VLAN.objects.create(vid=4094, name="last")
        ports = [sync_port(1, "eth1", **port_vlans("tagged", None, range(1, 4095)))]
        plan = _plan(device, ports)[1]
        digest = plan.effects.vlans

        assert len(plan.vlans.tagged) == 4094
        assert len(digest) == 64
        VLAN.objects.create(vid=1, name="first")
        assert _plan(device, ports)[1].effects.vlans != digest

    def test_an_unresolved_vid_keeps_only_the_tagged_vlan_that_has_it(self):
        device = _device("plan-vlan-keep")
        plan = _plan(device, [sync_port(1, "eth1", **port_vlans("tagged", None, [10, 20]))], vlans={1: {20: GLOBAL}})[1]

        assert plan.vlans.tagged_vlan_ids({7: 10, 8: 30}) == {7}


def test_an_interface_that_the_user_may_not_view_reads_as_absent():
    """Only the sync itself says that the port has an interface, and it does not name it."""
    device = _device("plan-hidden")
    hidden = [bound_interface(device, "private", 100, iface_type="1000base-t"), bound_interface(device, "eth2", 2)]
    scope = {"name": "eth1"}
    user = _user("plan-hidden-user", view=scope, change=scope)
    ports = [sync_port(1, "eth1"), sync_port(2, "eth2"), sync_port(100, "Po1", if_type=LAG_TYPE)]
    stack = [port_pair(1, 100), port_pair(2, 100)]
    hidden_plans = _plan(device, ports, port_stack=stack, user=user)
    for interface in hidden:
        interface.delete()
    absent_plans = _plan(device, ports, port_stack=stack, user=user)

    assert [hidden_plans[port].refusal for port in (1, 2, 100)] == [None, UNSAFE_MATCH_REASON, UNSAFE_MATCH_REASON]
    assert hidden_plans[1] == absent_plans[1]
    for port in (2, 100):
        operation = absent_plans[port].operation
        assert (
            replace(hidden_plans[port], operation=operation, refusal=None, refusal_hidden=False) == absent_plans[port]
        )
