"""
Coverage tests for views/mixins.py missing lines.

Targets:
  - LibreNMSAPIMixin.get_context_data (lines 277-282): AttributeError fallback path
  - VlanAssignmentMixin.get_vlan_groups_for_device (lines 368-387): region/sitegroup/location/rack branches
  - VlanAssignmentMixin._get_vlan_groups_for_scope (lines 564-576)
"""

import pytest

from netbox_librenms_plugin.tests.conftest import configure_librenms_servers, configure_no_librenms_servers


def server_entry(key, *, display_name=None):
    """Return a usable server mapping, so build_librenms_api() binds a client for *key*."""
    return {
        "librenms_url": f"https://{key}.librenms.test",
        "api_token": f"token-{key}",
        "display_name": display_name or key.title(),
    }


# =============================================================================
# LibreNMSAPIMixin.get_context_data
# =============================================================================


@pytest.mark.django_db
class TestLibreNMSAPIMixinActiveServerKey:
    """LibreNMSAPIMixin.active_server_key: the bound client's key or 'default', never building a client."""

    def _mixin(self):
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        return object.__new__(LibreNMSAPIMixin)

    def test_returns_bound_client_server_key(self, settings):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        configure_librenms_servers(settings, {"prod": server_entry("prod")})
        mixin = self._mixin()
        mixin._librenms_api = LibreNMSAPI(server_key="prod")

        assert mixin.active_server_key == "prod"

    def test_returns_default_without_building_client_when_unbound(self, settings):
        """The rebind-fail render path has no client bound; the property must answer without building one."""
        # No usable server at all: the lazy librenms_api property would raise here, so a
        # "default" answer proves the property was never consulted.
        configure_no_librenms_servers(settings)
        mixin = self._mixin()
        mixin._librenms_api = None

        assert mixin.active_server_key == "default"
        assert mixin._librenms_api is None


@pytest.mark.django_db
class TestRenderSyncPartial:
    """render_sync_partial: the chokepoint that injects migrated-context into every partial render."""

    def test_merges_real_migrated_context_and_write_permission_into_view_context(self):
        """A real migrated donor's marker + winner + the request user's has_write_permission are merged into the partial context (real build_migrated_context, not a stub re-asserting the dict merge)."""
        from django.test import RequestFactory, override_settings

        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin, LibreNMSPermissionMixin

        winner = make_device("rsp-winner")
        donor = make_device("rsp-donor")
        apply_mapping_change(donor, mark_migrated(donor, winner.pk, "prod"))  # real _migrated_to marker under "prod"
        donor.save()

        # Real sync views combine both mixins (BaseLibreNMSSyncView / BaseIPAddressTableView); build a
        # matching self so render_sync_partial can resolve has_write_permission from the request user.
        class _SyncView(LibreNMSPermissionMixin, LibreNMSAPIMixin):
            partial_template_name = "tmpl.html"

        m = object.__new__(_SyncView)
        request = RequestFactory().post("/")
        request.user = make_superuser()
        m.request = request
        templates = [
            {
                "BACKEND": "django.template.backends.django.DjangoTemplates",
                "APP_DIRS": False,
                "OPTIONS": {
                    "loaders": [
                        (
                            "django.template.loaders.locmem.Loader",
                            {
                                "tmpl.html": "{{ vlan_sync }}|{{ migrated_to_marker.device_id }}|"
                                "{{ migrated_to_winner.pk }}|{{ has_write_permission }}"
                            },
                        )
                    ]
                },
            }
        ]
        with override_settings(TEMPLATES=templates):
            response = m.render_sync_partial(request, donor, "prod", {"vlan_sync": "X"})

        assert response.content.decode() == f"X|{winner.pk}|{winner.pk}|True"


@pytest.mark.django_db
class TestBuildMigratedContextLazyWinner:
    """build_migrated_context defers the winner Device lookup to a lazy proxy (cable/module/VLAN partials never read it)."""

    @staticmethod
    def _winner_lookups(cap, pk):
        return [q["sql"] for q in cap.captured_queries if "dcim_device" in q["sql"] and f"= {pk}" in q["sql"]]

    def test_winner_lookup_deferred_until_the_proxy_is_read(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.tests.conftest import make_device, make_superuser
        from netbox_librenms_plugin.utils import build_migrated_context
        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change

        winner = make_device("bmc-winner")
        donor = make_device("bmc-donor")
        apply_mapping_change(donor, mark_migrated(donor, winner.pk, "default"))
        donor.save()
        viewer = make_superuser("bmc-viewer")

        # Building the context must NOT fetch the winner row (the boolean-only partials never read it).
        with CaptureQueriesContext(connection) as cap_build:
            ctx = build_migrated_context(donor, "default", user=viewer)
        assert ctx["migrated_to_marker"].device_id == winner.pk  # banner boolean present
        assert self._winner_lookups(cap_build, winner.pk) == []  # winner Device not fetched yet

        # Reading the proxy (the interface/IP partials do) resolves the real Device — one query.
        with CaptureQueriesContext(connection) as cap_access:
            assert ctx["migrated_to_winner"].pk == winner.pk
        assert self._winner_lookups(cap_access, winner.pk)  # the deferred lookup fired on access

    def test_self_pointing_marker_suppressed_without_a_winner_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from netbox_librenms_plugin.server_mappings import mark_migrated
        from netbox_librenms_plugin.tests.conftest import make_device
        from netbox_librenms_plugin.tests.mapping_fixtures import apply_mapping_change
        from netbox_librenms_plugin.utils import build_migrated_context

        donor = make_device("bmc-self")
        # A self-pointing marker (device_id == donor.pk) is corrupt: it must not flip the donor into
        # migrated mode, and the suppression happens in memory — no winner Device fetch.
        apply_mapping_change(donor, mark_migrated(donor, donor.pk, "default", at="x")).save()
        with CaptureQueriesContext(connection) as cap:
            ctx = build_migrated_context(donor, "default")
        assert ctx["migrated_to_marker"] is None
        assert ctx["migrated_to_winner"] is None
        assert self._winner_lookups(cap, donor.pk) == []  # suppression is in-memory


@pytest.mark.django_db
class TestLibreNMSAPIMixinRebindApiForServer:
    """LibreNMSAPIMixin.rebind_api_for_server: POST-scoped API client for base views."""

    def _mixin(self, bound_key=None):
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        mixin = object.__new__(LibreNMSAPIMixin)
        mixin._librenms_api = None if bound_key is None else LibreNMSAPI(server_key=bound_key)
        return mixin

    def test_empty_key_keeps_session_api(self, settings):
        """No POSTed key: return the bound client's key and leave the client in place."""
        configure_librenms_servers(settings, {"default": server_entry("default"), "prod": server_entry("prod")})
        mixin = self._mixin("default")
        original = mixin._librenms_api

        assert mixin.rebind_api_for_server("") == "default"
        assert mixin.rebind_api_for_server(None) == "default"
        assert mixin._librenms_api is original

    def test_valid_key_rebinds_and_returns_key(self, settings):
        configure_librenms_servers(settings, {"default": server_entry("default"), "prod": server_entry("prod")})
        mixin = self._mixin("default")
        original = mixin._librenms_api

        result = mixin.rebind_api_for_server("prod")

        assert result == "prod"
        assert mixin._librenms_api is not original
        assert mixin._librenms_api.server_key == "prod"

    def test_returns_resolved_key_not_raw_post_value(self, settings):
        """With no 'default' configured the auto-default falls back, so the resolved key differs."""
        configure_librenms_servers(settings, {"primary": server_entry("primary")})
        mixin = self._mixin("primary")

        result = mixin.rebind_api_for_server("default")

        assert result == "primary"
        assert mixin._librenms_api.server_key == "primary"

    def test_unknown_key_returns_none_without_rebinding(self, settings):
        """A stale or tampered key leaves the bound client untouched."""
        configure_librenms_servers(settings, {"default": server_entry("default")})
        mixin = self._mixin("default")
        original = mixin._librenms_api

        assert mixin.rebind_api_for_server("ghost") is None
        assert mixin._librenms_api is original

    def test_empty_key_no_cached_api_builds_default(self, settings):
        """No POSTed key and no cached client builds the default and caches it for reuse."""
        configure_librenms_servers(settings, {"default": server_entry("default")})
        mixin = self._mixin()

        assert mixin.rebind_api_for_server("") == "default"
        assert mixin._librenms_api is not None
        assert mixin._librenms_api.server_key == "default"

    def test_empty_key_misconfigured_default_returns_none(self, settings):
        """A default that cannot be bound fails closed with None instead of raising."""
        configure_librenms_servers(settings, {"default": {"librenms_url": "", "api_token": ""}})
        mixin = self._mixin()

        assert mixin.rebind_api_for_server("") is None
        assert mixin._librenms_api is None


@pytest.mark.django_db
class TestLibreNMSAPIMixinResolveGetRenderServerKey:
    """LibreNMSAPIMixin.resolve_get_render_server_key: GET-render cache-scope resolution."""

    @staticmethod
    def _request(server_key=None):
        from django.test import RequestFactory

        query = {} if server_key is None else {"server_key": server_key}
        return RequestFactory().get("/", query)

    def _mixin(self):
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        mixin = object.__new__(LibreNMSAPIMixin)
        mixin._librenms_api = None
        return mixin

    def test_blank_key_misconfigured_default_does_not_rebuild_client(self, settings):
        """A blank key with an unbindable default degrades to no scope and leaves the client unbound."""
        configure_librenms_servers(settings, {"default": {"librenms_url": "", "api_token": ""}})
        mixin = self._mixin()

        scoped, unresolved = mixin.resolve_get_render_server_key(self._request())

        assert mixin._librenms_api is None
        assert unresolved is False
        assert scoped is None

    def test_blank_key_reads_cached_client_key_without_rebuild(self, settings):
        """A blank key returns the already-bound client's key rather than rebuilding one."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI

        configure_librenms_servers(settings, {"default": server_entry("default"), "prod": server_entry("prod")})
        mixin = self._mixin()
        mixin._librenms_api = LibreNMSAPI(server_key="prod")
        original = mixin._librenms_api

        scoped, unresolved = mixin.resolve_get_render_server_key(self._request())

        assert mixin._librenms_api is original
        assert unresolved is False
        assert scoped == "prod"

    def test_unknown_requested_key_flags_unresolved(self, settings):
        """A named server that no longer resolves is reported back as unresolved."""
        configure_librenms_servers(settings, {"default": server_entry("default")})
        mixin = self._mixin()

        scoped, unresolved = mixin.resolve_get_render_server_key(self._request("ghost"))

        assert (scoped, unresolved) == ("ghost", True)


@pytest.mark.django_db
class TestLibreNMSAPIMixinGetContextData:
    """LibreNMSAPIMixin.get_context_data merges the active server's info into the view context."""

    def test_get_context_data_super_succeeds(self, settings):
        """A cooperating base class keeps its context, with the server info merged in."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        configure_librenms_servers(settings, {"default": server_entry("default", display_name="Default")})

        class FakeBase:
            def get_context_data(self, **kwargs):
                return {"from_super": True, **kwargs}

        class ConcreteView(LibreNMSAPIMixin, FakeBase):
            pass

        view = ConcreteView()
        view._librenms_api = LibreNMSAPI(server_key="default")

        ctx = view.get_context_data(extra="value")

        assert ctx["from_super"] is True
        assert ctx["extra"] == "value"
        assert ctx["librenms_server_info"]["display_name"] == "Default"
        assert ctx["librenms_server_info"]["server_key"] == "default"

    def test_get_context_data_attribute_error_falls_back_to_kwargs(self, settings):
        """With no cooperating base class the kwargs become the context."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        configure_librenms_servers(settings, {"default": server_entry("default")})
        # object.__new__ leaves no base get_context_data, so super() raises AttributeError inside.
        mixin = object.__new__(LibreNMSAPIMixin)
        mixin._librenms_api = LibreNMSAPI(server_key="default")

        ctx = mixin.get_context_data(foo="bar", num=42)

        assert ctx["foo"] == "bar"
        assert ctx["num"] == 42
        assert ctx["librenms_server_info"]["url"] == "https://default.librenms.test"

    def test_get_context_data_empty_kwargs_still_adds_server_info(self, settings):
        """Server info is added even when the fallback context starts empty."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        configure_librenms_servers(settings, {"prod": server_entry("prod", display_name="Production")})
        mixin = object.__new__(LibreNMSAPIMixin)
        mixin._librenms_api = LibreNMSAPI(server_key="prod")

        ctx = mixin.get_context_data()

        assert set(ctx) == {"librenms_server_info"}
        assert ctx["librenms_server_info"]["display_name"] == "Production"
        assert ctx["librenms_server_info"]["is_legacy"] is False


# =============================================================================
# VlanAssignmentMixin.get_vlan_groups_for_device – inner branches
# =============================================================================


class TestGetVlanGroupsForDeviceInnerBranches:
    """Cover the region, site-group, location and rack branches of get_vlan_groups_for_devices."""

    def _make_mixin(self):
        from netbox_librenms_plugin.views.mixins import VlanAssignmentMixin

        return object.__new__(VlanAssignmentMixin)

    @staticmethod
    def _scoped_group(name, scope):
        """Create a VLAN group scoped to one object, or a global group when scope is None."""
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import VLANGroup

        slug = name.lower().replace(" ", "-")
        if scope is None:
            return VLANGroup.objects.create(name=name, slug=slug)
        return VLANGroup.objects.create(
            name=name,
            slug=slug,
            scope_type=ContentType.objects.get_for_model(type(scope)),
            scope_id=scope.pk,
        )

    @pytest.mark.django_db
    def test_region_ancestors_are_searched(self):
        """A group scoped to the site's parent region is returned, so the region walk must run."""
        from dcim.models import Region, Site

        from netbox_librenms_plugin.tests.conftest import make_device

        mixin = self._make_mixin()
        parent_region = Region.objects.create(name="Scope parent region", slug="scope-parent-region")
        child_region = Region.objects.create(name="Scope child region", slug="scope-child-region", parent=parent_region)
        other_region = Region.objects.create(name="Scope other region", slug="scope-other-region")
        device = make_device("scope-region-device")
        device.site = Site.objects.create(name="Scope region site", slug="scope-region-site", region=child_region)
        device.save(update_fields=["site"])

        parent_group = self._scoped_group("Scope parent region group", parent_region)
        other_group = self._scoped_group("Scope other region group", other_region)

        groups = mixin.get_vlan_groups_for_device(device)

        assert parent_group in groups
        assert other_group not in groups

    @pytest.mark.django_db
    def test_site_group_ancestors_are_searched(self):
        """A group scoped to the site group's parent is returned, so the site-group walk must run."""
        from dcim.models import Site, SiteGroup

        from netbox_librenms_plugin.tests.conftest import make_device

        mixin = self._make_mixin()
        parent_site_group = SiteGroup.objects.create(name="Scope parent sitegroup", slug="scope-parent-sitegroup")
        child_site_group = SiteGroup.objects.create(
            name="Scope child sitegroup", slug="scope-child-sitegroup", parent=parent_site_group
        )
        other_site_group = SiteGroup.objects.create(name="Scope other sitegroup", slug="scope-other-sitegroup")
        device = make_device("scope-sitegroup-device")
        device.site = Site.objects.create(
            name="Scope sitegroup site", slug="scope-sitegroup-site", group=child_site_group
        )
        device.save(update_fields=["site"])

        parent_group = self._scoped_group("Scope parent sitegroup group", parent_site_group)
        other_group = self._scoped_group("Scope other sitegroup group", other_site_group)

        groups = mixin.get_vlan_groups_for_device(device)

        assert parent_group in groups
        assert other_group not in groups

    @pytest.mark.django_db
    def test_location_ancestors_are_searched(self):
        """A group scoped to the device location's parent is returned, so the location walk must run."""
        from dcim.models import Location

        from netbox_librenms_plugin.tests.conftest import make_device

        mixin = self._make_mixin()
        device = make_device("scope-location-device")
        parent_location = Location.objects.create(
            name="Scope parent location", slug="scope-parent-location", site=device.site, status="active"
        )
        child_location = Location.objects.create(
            name="Scope child location",
            slug="scope-child-location",
            site=device.site,
            status="active",
            parent=parent_location,
        )
        sibling_location = Location.objects.create(
            name="Scope sibling location", slug="scope-sibling-location", site=device.site, status="active"
        )
        device.location = child_location
        device.save(update_fields=["location"])

        parent_group = self._scoped_group("Scope parent location group", parent_location)
        sibling_group = self._scoped_group("Scope sibling location group", sibling_location)

        groups = mixin.get_vlan_groups_for_device(device)

        assert parent_group in groups
        assert sibling_group not in groups

    @pytest.mark.django_db
    def test_rack_scoped_groups_are_returned(self):
        """A group scoped to the device's rack is returned; another rack's group is not."""
        from dcim.models import Rack

        from netbox_librenms_plugin.tests.conftest import make_device

        mixin = self._make_mixin()
        device = make_device("scope-rack-device")
        rack = Rack.objects.create(name="Scope rack", site=device.site, status="active")
        other_rack = Rack.objects.create(name="Scope other rack", site=device.site, status="active")
        device.rack = rack
        device.save(update_fields=["rack"])

        rack_group = self._scoped_group("Scope rack group", rack)
        other_group = self._scoped_group("Scope other rack group", other_rack)

        groups = mixin.get_vlan_groups_for_device(device)

        assert rack_group in groups
        assert other_group not in groups

    @pytest.mark.django_db
    def test_every_scope_of_one_device_is_collected_and_sorted(self):
        """One device carrying all five scopes collects a group from each, plus the global groups."""
        from dcim.models import Location, Rack, Region, Site, SiteGroup

        from netbox_librenms_plugin.tests.conftest import make_device

        mixin = self._make_mixin()
        region = Region.objects.create(name="Combined region", slug="combined-region")
        site_group = SiteGroup.objects.create(name="Combined sitegroup", slug="combined-sitegroup")
        site = Site.objects.create(name="Combined site", slug="combined-site", region=region, group=site_group)
        device = make_device("scope-combined-device")
        device.site = site
        device.save(update_fields=["site"])
        location = Location.objects.create(
            name="Combined location", slug="combined-location", site=site, status="active"
        )
        rack = Rack.objects.create(name="Combined rack", site=site, status="active")
        device.location = location
        device.rack = rack
        device.save(update_fields=["location", "rack"])

        expected = {
            self._scoped_group("Combined site group", site),
            self._scoped_group("Combined region group", region),
            self._scoped_group("Combined sitegroup group", site_group),
            self._scoped_group("Combined location group", location),
            self._scoped_group("Combined rack group", rack),
            self._scoped_group("Combined global group", None),
        }
        unrelated = self._scoped_group(
            "Combined unrelated site group",
            Site.objects.create(name="Combined unrelated site", slug="combined-unrelated-site"),
        )

        groups = mixin.get_vlan_groups_for_device(device)

        assert expected.issubset(set(groups))
        assert unrelated not in groups
        assert [group.name.lower() for group in groups] == sorted(group.name.lower() for group in groups)

    @pytest.mark.django_db
    def test_scope_comparison_reuses_the_supplied_scoped_groups(self, django_user_model):
        """A caller-provided scoped group list must prevent a duplicate scoped lookup."""
        from netbox_librenms_plugin.views.mixins import VlanAssignmentMixin

        class TrackingVlanAssignmentMixin(VlanAssignmentMixin):
            def __init__(self):
                self.scope_users = []

            def get_vlan_groups_for_devices(self, devices, user=None):
                self.scope_users.append(user)
                return super().get_vlan_groups_for_devices(devices, user=user)

        user = django_user_model.objects.create_user(username="scope-cache-user")
        mixin = TrackingVlanAssignmentMixin()

        mixin.vlan_scope_is_incomplete([], user, scoped_groups=[])

        assert mixin.scope_users == [None]


# =============================================================================
# VlanAssignmentMixin._get_vlan_groups_for_scope
# =============================================================================


class TestGetVlanGroupsForScope:
    """Tests for VlanAssignmentMixin._get_vlan_groups_for_scope (lines 564-576)."""

    def _make_mixin(self):
        from netbox_librenms_plugin.views.mixins import VlanAssignmentMixin

        return object.__new__(VlanAssignmentMixin)

    @pytest.mark.django_db
    def test_empty_objects_returns_none_queryset(self, django_assert_num_queries):
        """Empty objects list → VLANGroup.objects.none() (line 568)."""
        from dcim.models import Site
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import VLANGroup

        mixin = self._make_mixin()
        site = Site.objects.create(name="Empty scope site", slug="empty-scope-site")
        VLANGroup.objects.create(
            name="Empty scope existing group",
            slug="empty-scope-existing-group",
            scope_type=ContentType.objects.get_for_model(Site),
            scope_id=site.pk,
        )

        result = mixin._get_vlan_groups_for_scope(Site, [])

        with django_assert_num_queries(0):
            assert list(result) == []

    @pytest.mark.django_db
    def test_all_none_pks_returns_none_queryset(self, django_assert_num_queries):
        """Objects with only None PKs → VLANGroup.objects.none() (line 574)."""
        from dcim.models import Site
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import VLANGroup

        mixin = self._make_mixin()
        saved_site = Site.objects.create(name="Saved scope site", slug="saved-scope-site")
        VLANGroup.objects.create(
            name="Saved scope existing group",
            slug="saved-scope-existing-group",
            scope_type=ContentType.objects.get_for_model(Site),
            scope_id=saved_site.pk,
        )
        unsaved_site = Site(name="Unsaved scope site", slug="unsaved-scope-site")

        result = mixin._get_vlan_groups_for_scope(Site, [unsaved_site])

        with django_assert_num_queries(0):
            assert list(result) == []

    @pytest.mark.django_db
    def test_valid_objects_queries_vlan_groups(self):
        """Valid objects list queries VLANGroup with correct scope args (line 576)."""
        from dcim.models import Site
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import VLANGroup

        mixin = self._make_mixin()
        site = Site.objects.create(name="Valid scope site", slug="valid-scope-site")
        other_site = Site.objects.create(name="Other valid scope site", slug="other-valid-scope-site")
        site_type = ContentType.objects.get_for_model(Site)
        expected_group = VLANGroup.objects.create(
            name="Valid scope group",
            slug="valid-scope-group",
            scope_type=site_type,
            scope_id=site.pk,
        )
        VLANGroup.objects.create(
            name="Other valid scope group",
            slug="other-valid-scope-group",
            scope_type=site_type,
            scope_id=other_site.pk,
        )
        VLANGroup.objects.create(name="Valid scope global group", slug="valid-scope-global-group")

        result = mixin._get_vlan_groups_for_scope(Site, [site])

        assert list(result) == [expected_group]

    @pytest.mark.django_db
    def test_mixed_none_and_valid_pks_excludes_none(self):
        """Objects with mixed None/valid PKs: only valid PKs used in filter."""
        from dcim.models import Site
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import VLANGroup

        mixin = self._make_mixin()
        valid_site = Site.objects.create(name="Mixed valid scope site", slug="mixed-valid-scope-site")
        other_site = Site.objects.create(name="Mixed other scope site", slug="mixed-other-scope-site")
        unsaved_site = Site(name="Mixed unsaved scope site", slug="mixed-unsaved-scope-site")
        site_type = ContentType.objects.get_for_model(Site)
        expected_group = VLANGroup.objects.create(
            name="Mixed valid scope group",
            slug="mixed-valid-scope-group",
            scope_type=site_type,
            scope_id=valid_site.pk,
        )
        VLANGroup.objects.create(
            name="Mixed other scope group",
            slug="mixed-other-scope-group",
            scope_type=site_type,
            scope_id=other_site.pk,
        )

        result = mixin._get_vlan_groups_for_scope(Site, [unsaved_site, valid_site])

        assert list(result) == [expected_group]


class TestRenderServerKeyDegradation:
    """LibreNMSAPIMixin._render_server_key degrades a misconfigured default to None and is shared across views."""

    @pytest.mark.django_db
    def test_render_server_key_returns_none_on_broken_default(self):
        """A misconfigured default must not raise out of a render path; it degrades to None."""
        from django.test import override_settings

        from netbox_librenms_plugin.views.base.ip_addresses_view import BaseIPAddressTableView

        view = object.__new__(BaseIPAddressTableView)
        view._librenms_api = None  # live property -> LibreNMSAPI() would raise ValueError

        with override_settings(PLUGINS_CONFIG={"netbox_librenms_plugin": {"servers": {"default": {}}}}):
            assert view._render_server_key() is None

    def test_render_server_key_is_shared_from_mixin(self):
        """The IP and cable table views inherit ONE _render_server_key (no per-view duplicate)."""
        from netbox_librenms_plugin.views.base.cables_view import BaseCableTableView
        from netbox_librenms_plugin.views.base.ip_addresses_view import BaseIPAddressTableView
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        assert BaseIPAddressTableView._render_server_key is LibreNMSAPIMixin._render_server_key
        assert BaseCableTableView._render_server_key is LibreNMSAPIMixin._render_server_key

    @pytest.mark.django_db
    def test_sync_page_subclass_keeps_render_server_key_method_callable(self, settings):
        """A real sync-page subclass must not shadow the mixin's render-key resolver."""
        from netbox_librenms_plugin.librenms_api import LibreNMSAPI
        from netbox_librenms_plugin.views.object_sync.devices import DeviceLibreNMSSyncView

        configure_librenms_servers(settings, {"active": server_entry("active")})
        view = DeviceLibreNMSSyncView()
        view._librenms_api = LibreNMSAPI(server_key="active")

        assert view._render_server_key() == "active"


@pytest.mark.django_db  # the blank rebind reads the selected server from LibreNMSSettings
class TestRebindApiForServerOrDefault:
    """Verify that rebinding keeps valid keys and avoids the literal default when a configured key can resolve."""

    _CONFIG = {
        "netbox_librenms_plugin": {
            "servers": {
                "prod-a": {"librenms_url": "https://a.example", "api_token": "tok-a"},
                "prod-b": {"librenms_url": "https://b.example", "api_token": "tok-b"},
            }
        }
    }

    def _mixin(self):
        from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin

        mixin = object.__new__(LibreNMSAPIMixin)
        mixin._librenms_api = None
        return mixin

    def test_unresolvable_key_degrades_to_a_configured_server(self):
        from django.test import override_settings

        mixin = self._mixin()
        with override_settings(PLUGINS_CONFIG=self._CONFIG):
            resolved = mixin.rebind_api_for_server_or_default("server-that-was-deleted")

        assert resolved in {"prod-a", "prod-b"}
        assert resolved != "default"  # the literal would be a namespace nothing else reads
        assert mixin._librenms_api.server_key == resolved  # and the client is actually bound to it

    def test_resolvable_key_is_kept(self):
        from django.test import override_settings

        mixin = self._mixin()
        with override_settings(PLUGINS_CONFIG=self._CONFIG):
            assert mixin.rebind_api_for_server_or_default("prod-b") == "prod-b"

    def test_falls_back_to_active_key_when_no_server_can_be_built(self):
        """With nothing configurable at all, the degrade must still answer (and never raise)."""
        from django.test import override_settings

        mixin = self._mixin()
        with override_settings(PLUGINS_CONFIG={"netbox_librenms_plugin": {"servers": {}}}):
            assert mixin.rebind_api_for_server_or_default("anything") == "default"
