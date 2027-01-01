"""Tests for reserved metadata in server-scoped object mappings."""

from types import SimpleNamespace

import pytest
from django.core.exceptions import ImproperlyConfigured

from netbox_librenms_plugin import LibreNMSSyncConfig
from netbox_librenms_plugin.server_mappings import (
    PREFERRED_SERVER_FIELD,
    assign_own,
    mapped_device_servers,
    read_mapping,
)
from netbox_librenms_plugin.mapping_owner import OwnerProblem, mapping_ownership
from netbox_librenms_plugin.tests.conftest import make_device, make_virtual_chassis_members
from netbox_librenms_plugin.tests.mapping_fixtures import mapping_summary, seed_mapping, seed_stored_mapping


def test_reserved_preference_key_is_rejected_in_server_configuration():
    """A configured server cannot collide with stored preference metadata."""
    config = SimpleNamespace(name="netbox_librenms_plugin")

    with pytest.raises(ImproperlyConfigured, match="reserved for object metadata"):
        LibreNMSSyncConfig._validate_multi_server_config(
            config,
            {
                PREFERRED_SERVER_FIELD: {
                    "librenms_url": "https://librenms.example.com",
                    "api_token": "test-token",
                }
            },
        )


@pytest.mark.parametrize("server_key", [" primary ", "dc__west", "east_", "contains"])
def test_unsafe_server_key_is_rejected_in_server_configuration(server_key):
    """Configured keys must preserve identity and remain one JSON path component."""
    config = SimpleNamespace(name="netbox_librenms_plugin")

    with pytest.raises(ImproperlyConfigured, match="invalid"):
        LibreNMSSyncConfig._validate_multi_server_config(
            config,
            {
                server_key: {
                    "librenms_url": "https://librenms.example.com",
                    "api_token": "test-token",
                }
            },
        )


@pytest.mark.django_db
def test_a_stored_key_that_ends_in_an_underscore_is_no_server():
    """Django reads "east___id" as the key "east" and "_id", so no lookup could find such an entry."""
    device = seed_stored_mapping(make_device("underscore-key-servers"), {"east_": {"id": 10}, "primary": 42}, save=True)

    assert [(entry.server, entry.own_id) for entry in read_mapping(device).servers] == [("primary", 42)]
    assert mapped_device_servers(device) == ("primary",)


@pytest.mark.django_db
def test_mapping_servers_exclude_reserved_preference_metadata():
    """Server enumeration cannot treat preference metadata as an identity."""
    device = seed_mapping(make_device("reserved-metadata-servers"), "primary", own=42, save=False)
    seed_mapping(device, "13521", preferred=True)

    assert [(entry.server, entry.own_id) for entry in read_mapping(device).servers] == [("primary", 42)]
    assert mapped_device_servers(device) == ("primary",)


def test_identity_reader_and_writer_reject_reserved_metadata_key():
    """Keyed identity access fails fast before it can read or overwrite metadata."""
    from dcim.models import Device

    obj = seed_mapping(Device(), "primary", preferred=True, save=False)

    with pytest.raises(ValueError, match="reserved for object metadata"):
        read_mapping(obj).own_id(PREFERRED_SERVER_FIELD)
    with pytest.raises(ValueError, match="reserved for object metadata"):
        assign_own(obj, PREFERRED_SERVER_FIELD, 42, verdict=None)
    assert mapping_summary(obj) == {"preferred": "primary"}


@pytest.mark.django_db
def test_numeric_preference_metadata_on_another_member_is_misplaced_mapping_data():
    """A preference whose value looks like an ID never makes a member the owner: it is misplaced mapping data."""
    _chassis, (master, metadata_member) = make_virtual_chassis_members("reserved-owner", count=2)
    seed_mapping(master, "primary", own=13523)
    seed_mapping(metadata_member, "13522", preferred=True)

    ownership = mapping_ownership(master)

    assert ownership.problem is OwnerProblem.MISPLACED
    assert (ownership.master, ownership.holders) == (master, (metadata_member,))
