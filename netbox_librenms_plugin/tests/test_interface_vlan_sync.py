"""The VLAN groups in the scope of a device, and the VLAN fields that a LibreNMS port row gives."""

import pytest

from netbox_librenms_plugin.assessment.interfaces import parse_port_vlan_data


@pytest.mark.django_db
class TestVlanAssignmentMixin:
    """Tests for VlanAssignmentMixin methods."""

    @staticmethod
    def _mixin():
        from netbox_librenms_plugin.views.mixins import VlanAssignmentMixin

        return VlanAssignmentMixin()

    @staticmethod
    def _group(name, scope=None):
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

    def test_get_vlan_groups_for_device_includes_site_scoped(self):
        """A group scoped to the device's site is returned; another site's group is not."""
        from dcim.models import Site

        from netbox_librenms_plugin.tests.conftest import make_device

        device = make_device("ivs-site-scoped")
        other_site = Site.objects.create(name="IVS other site", slug="ivs-other-site")
        site_group = self._group("IVS site group", device.site)
        other_group = self._group("IVS other site group", other_site)

        groups = self._mixin().get_vlan_groups_for_device(device)

        assert site_group in groups
        assert other_group not in groups

    def test_get_vlan_groups_for_device_includes_global(self):
        """A device with no location context still receives the global groups."""
        from netbox_librenms_plugin.tests.conftest import make_device

        device = make_device("ivs-global")
        global_group = self._group("IVS global group")

        groups = self._mixin().get_vlan_groups_for_device(device)

        assert global_group in groups

    def test_get_ancestors_returns_hierarchy(self):
        """_get_ancestors walks a real location chain from the object up to the root."""
        from dcim.models import Location

        from netbox_librenms_plugin.tests.conftest import make_device

        device = make_device("ivs-ancestors")
        grandparent = Location.objects.create(
            name="IVS grandparent", slug="ivs-grandparent", site=device.site, status="active"
        )
        parent = Location.objects.create(
            name="IVS parent", slug="ivs-parent", site=device.site, status="active", parent=grandparent
        )
        child = Location.objects.create(
            name="IVS child", slug="ivs-child", site=device.site, status="active", parent=parent
        )

        ancestors = self._mixin()._get_ancestors(child)

        assert ancestors == [child, parent, grandparent]


@pytest.mark.django_db
class TestPortVlanEnrichment:
    """Tests for port VLAN data enrichment."""

    def test_parse_port_vlan_data_access_port(self):
        """An untagged-only port parses as access mode."""
        port_data = {
            "port_id": 1234,
            "ifName": "Gi1/0/1",
            "ifDescr": "GigabitEthernet1/0/1",
            "ifVlan": "100",
            "ifTrunk": None,
        }

        result = parse_port_vlan_data(port_data, "ifName")

        assert result["port_id"] == 1234
        assert result["interface_name"] == "Gi1/0/1"
        assert result["mode"] == "access"
        assert result["untagged_vlan"] == 100
        assert result["tagged_vlans"] == []

    def test_parse_port_vlan_data_trunk_port(self):
        """A trunk port keeps its untagged VID and lists the tagged ones."""
        port_data = {
            "port_id": 5678,
            "ifName": "Te1/1/1",
            "ifDescr": "TenGigabitEthernet1/1/1",
            "ifVlan": "90",
            "ifTrunk": "dot1Q",
            "vlans": [
                {"vlan": 90, "untagged": 1, "state": "unknown"},
                {"vlan": 50, "untagged": 0, "state": "forwarding"},
                {"vlan": 60, "untagged": 0, "state": "forwarding"},
            ],
        }

        result = parse_port_vlan_data(port_data, "ifName")

        assert result["port_id"] == 5678
        assert result["interface_name"] == "Te1/1/1"
        assert result["mode"] == "tagged"
        assert result["untagged_vlan"] == 90
        assert sorted(result["tagged_vlans"]) == [50, 60]

    def test_parse_port_vlan_data_uses_interface_name_field(self):
        """The caller's field choice decides which LibreNMS name reaches the row."""
        port_data = {
            "port_id": 1234,
            "ifName": "Gi1/0/1",
            "ifDescr": "GigabitEthernet1/0/1",
            "ifVlan": "100",
            "ifTrunk": None,
        }

        result = parse_port_vlan_data(port_data, "ifDescr")

        assert result["interface_name"] == "GigabitEthernet1/0/1"
