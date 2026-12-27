"""Where a VID resolves in NetBox: the choice of a scope, and what a row offers for it."""

import pytest
from dcim.models import Location, Rack, Region, Site, SiteGroup
from django.contrib.contenttypes.models import ContentType
from ipam.models import VLAN, VLANGroup

from netbox_librenms_plugin.assessment.vlans import (
    GLOBAL,
    VLANState,
    choice_group,
    group_ranks,
    resolve_vlan,
    scope_choice,
)
from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server, make_device, make_superuser
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.vlan_intent_helpers import chosen_token, message_texts, seed_vlans, sync, tab_tokens

VID = 710


def _group(name, scope=None):
    scoped = {} if scope is None else {"scope_type": ContentType.objects.get_for_model(scope), "scope_id": scope.pk}
    return VLANGroup.objects.create(name=name, slug=name.lower().replace(" ", "-"), **scoped)


def _vlan(group, name="Users", vid=VID):
    return VLAN.objects.create(vid=vid, name=name, group=group)


def _resolve(device, groups, choice=None):
    """Resolve the VID among the stored VLANs, with *groups* as the groups in scope."""
    return resolve_vlan(VID, choice, group_ranks(groups, device), {VID: list(VLAN.objects.filter(vid=VID))})


@pytest.mark.django_db
class TestTheAutomaticRule:
    """Without a choice, the most specific group that has the VID wins."""

    def test_the_most_specific_group_with_the_vid_wins(self):
        device = make_device("vlan-res-specific")
        location = Location.objects.create(name="Res room", slug="res-room", site=device.site, status="active")
        device.location = location
        device.save()
        room, site, unscoped = _group("Res room", location), _group("Res site", device.site), _group("Res any")
        for group in (unscoped, site, None):
            _vlan(group)
        site_vlan = VLAN.objects.get(vid=VID, group=site)

        # The group of the room is more specific, but it has no VLAN with the VID.
        resolution = _resolve(device, [room, site, unscoped])

        assert (resolution.state, resolution.scope, resolution.vlan) == (
            VLANState.RESOLVED,
            scope_choice(site.pk),
            site_vlan,
        )

    def test_the_nearest_scope_of_the_device_ranks_first(self):
        """Rack, location, parent location, site, site group, region, no scope; a scope that is not the device's is last."""
        region = Region.objects.create(name="Res region", slug="res-region")
        site_group = SiteGroup.objects.create(name="Res sites", slug="res-sites")
        site = Site.objects.create(name="Res rank site", slug="res-rank-site", region=region, group=site_group)
        floor = Location.objects.create(name="Res floor", slug="res-floor", site=site, status="active")
        cage = Location.objects.create(name="Res cage", slug="res-cage", site=site, status="active", parent=floor)
        rack = Rack.objects.create(name="Res rack", site=site, location=cage, status="active")
        elsewhere = Site.objects.create(name="Res elsewhere", slug="res-elsewhere")
        device = make_device("vlan-res-rank")
        device.site, device.location, device.rack = site, cage, rack
        scopes = [rack, cage, floor, site, site_group, region, None, elsewhere]
        groups = [_group(f"Res rank {index}", scope) for index, scope in enumerate(scopes)]

        ranks = group_ranks(groups, device)

        assert sorted(ranks, key=ranks.get) == [group.pk for group in groups]
        assert len(set(ranks.values())) == len(groups)

    def test_two_groups_that_match_equally_are_ambiguous_and_name_no_scope(self):
        device = make_device("vlan-res-tie")
        groups = [_group("Tie one", device.site), _group("Tie two", device.site)]
        # A global VLAN is no answer to a tie.
        for group in (*groups, None):
            _vlan(group)

        resolution = _resolve(device, groups)

        assert (resolution.state, resolution.scope, resolution.vlan) == (VLANState.AMBIGUOUS, None, None)

    def test_a_vid_that_no_group_in_scope_has_goes_to_the_global_scope(self):
        device = make_device("vlan-res-global")
        in_scope, elsewhere = _group("Res in scope", device.site), _group("Res elsewhere")
        _vlan(elsewhere)

        missing = _resolve(device, [in_scope])
        global_vlan = _vlan(None)
        found = _resolve(device, [in_scope])

        assert (missing.state, missing.scope) == (VLANState.MISSING, GLOBAL)
        assert (found.state, found.scope, found.vlan) == (VLANState.RESOLVED, GLOBAL, global_vlan)


@pytest.mark.django_db
class TestAChoice:
    """A choice is final: the VID never resolves in another scope."""

    def test_a_global_choice_does_not_take_the_vlan_of_a_group(self):
        device = make_device("vlan-res-choose-global")
        group = _group("Choose global", device.site)
        _vlan(group)

        resolution = _resolve(device, [group], GLOBAL)

        assert (resolution.state, resolution.scope) == (VLANState.MISSING, GLOBAL)

    def test_a_group_choice_does_not_take_the_vlan_of_another_scope(self):
        device = make_device("vlan-res-choose-group")
        chosen, other = _group("Choose this", device.site), _group("Choose other", device.site)
        for group in (other, None):
            _vlan(group)

        missing = _resolve(device, [chosen, other], scope_choice(chosen.pk))
        vlan = _vlan(chosen)
        found = _resolve(device, [chosen, other], scope_choice(chosen.pk))

        assert (missing.state, missing.scope) == (VLANState.MISSING, scope_choice(chosen.pk))
        assert (found.state, found.vlan) == (VLANState.RESOLVED, vlan)

    def test_a_group_that_is_not_in_scope_is_unavailable(self):
        device = make_device("vlan-res-unavailable")
        group = _group("Choose hidden")
        _vlan(group)

        resolution = _resolve(device, [], scope_choice(group.pk))

        assert (resolution.state, resolution.vlan) == (VLANState.UNAVAILABLE, None)

    def test_two_global_vlans_with_the_vid_are_ambiguous(self):
        device = make_device("vlan-res-two-global")
        _vlan(None, "One")
        _vlan(None, "Two")

        for choice in (None, GLOBAL):
            resolution = _resolve(device, [], choice)
            assert (resolution.state, resolution.scope) == (VLANState.AMBIGUOUS, GLOBAL)

    @pytest.mark.parametrize(
        "value", ["", None, "5", 5, "group:", "group:0", "group:05", "group:x", "group: 5", "Global"]
    )
    def test_any_other_value_is_no_choice(self, value):
        with pytest.raises(ValueError):
            choice_group(value)


@pytest.mark.django_db
class TestWhatARowOffers:
    """The VLANs tab offers, and its writer writes, only what the row resolves to."""

    @pytest.fixture(autouse=True)
    def _setup(self, client, settings):
        configure_default_librenms_server(settings)
        self.client = client
        self.device = seed_mapping(make_device("vlan-offer"), "default", own=71)
        seed_vlans(self.device, [{"vlan_vlan": VID, "vlan_name": "Users"}])
        client.force_login(make_superuser("vlan-offer-user"))

    def _token(self, group):
        return chosen_token(self.client, self.device, VID, group)

    def test_a_row_whose_group_is_ambiguous_offers_no_operation_until_the_user_chooses(self):
        first, second = _group("Offer one", self.device.site), _group("Offer two", self.device.site)
        for group in (first, second):
            _vlan(group, "Old")

        assert tab_tokens(self.client, self.device) == {VID: ""}

        response = sync(self.client, self.device, [self._token(second)], confirm=True, htmx=False)

        assert "VLANs synced: 1 updated." in message_texts(response)
        assert VLAN.objects.get(group=second, vid=VID).name == "Users"
        assert VLAN.objects.get(group=first, vid=VID).name == "Old"

    def test_a_global_choice_for_a_vid_of_a_group_creates_the_global_vlan(self):
        group = _group("Offer group", self.device.site)
        _vlan(group, "Old")

        sync(self.client, self.device, [self._token(None)], confirm=True, htmx=False)

        assert VLAN.objects.get(group=None, vid=VID).name == "Users"
        assert VLAN.objects.get(group=group, vid=VID).name == "Old"

    def test_a_group_that_left_the_scope_after_the_approval_is_refused(self):
        group = _group("Offer moved", self.device.site)
        token = self._token(group)
        elsewhere = Site.objects.create(name="Offer moved to", slug="offer-moved-to")
        group.scope_id = elsewhere.pk
        group.save()

        response = sync(self.client, self.device, [token], htmx=False)

        assert not VLAN.objects.filter(vid=VID).exists()
        assert any("target.group" in text for text in message_texts(response))
