"""
The IP sync POST runs as one retried transaction: a lock conflict never commits a part of the batch.

Every conflict here is a real PostgreSQL conflict with a second connection that holds a row lock,
under a short ``lock_timeout`` on the test's connection. The one patch counts the attempts and
calls through; it releases the second connection's lock when the second attempt starts.
"""

from types import SimpleNamespace

import pytest
from dcim.models import Interface
from django.urls import reverse
from ipam.models import IPAddress

from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_interface,
    make_superuser,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import SERVER_KEY
from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout, second_connection
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.test_interface_late_write import seed_ip_rows
from netbox_librenms_plugin.tests.test_ip_selection_draft import _checked
from netbox_librenms_plugin.tests.view_test_helpers import ip_tab, messages_on, select_ip_rows
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE
from netbox_librenms_plugin.views.sync.ip_addresses import SyncIPAddressesView

# Long enough for a blocked statement to be a real lock wait, short enough for two attempts.
LOCK_TIMEOUT_MS = 200
ROWS = [("198.18.30.10", 7031, "Ethernet1"), ("198.18.31.10", 7032, "Ethernet2")]
ROW_IDS = [f"{address}/24" for address, _, _ in ROWS]


@pytest.fixture(autouse=True)
def _server(settings):
    configure_default_librenms_server(settings)


@pytest.fixture
def attempts(monkeypatch):
    """Count IP sync attempts; ``before_retry`` runs when the second attempt starts."""
    real_attempt = SyncIPAddressesView._process_ip_sync
    state = SimpleNamespace(count=0, before_retry=None)

    def counting_attempt(self, *args, **kwargs):
        state.count += 1
        if state.count == 2 and state.before_retry is not None:
            state.before_retry()
        return real_attempt(self, *args, **kwargs)

    monkeypatch.setattr(SyncIPAddressesView, "_process_ip_sync", counting_attempt)
    return state


def _post(client, device, draft):
    """Post the bulk IP sync of the user's draft, with the missing interfaces created."""
    url = reverse(
        "plugins:netbox_librenms_plugin:sync_device_ip_addresses", kwargs={"object_type": "device", "pk": device.pk}
    )
    return client.post(url, {"server_key": SERVER_KEY, "create-missing-interfaces-toggle": "on", **draft})


def _two_rows(name):
    """A device with two interfaces and one cached IP row for each; the second row's interface is returned too."""
    device = seed_mapping(make_device(name), SERVER_KEY, own=44)
    first = make_interface(device, "Ethernet1", iface_type="1000base-t")
    second = make_interface(device, "Ethernet2", iface_type="1000base-t")
    seed_ip_rows(device, ROWS)
    return device, first, second


@transactional_db_with_all_apps()
def test_a_lock_conflict_in_one_row_rolls_back_the_batch_and_the_retry_syncs_every_row(client, attempts):
    device, first, second = _two_rows("ip-retry-once")
    client.force_login(make_superuser("ip-retry-once-user"))
    draft = select_ip_rows(client, device, ROW_IDS, server_key=SERVER_KEY)

    with second_connection() as other:
        lock_row(other, Interface, second.pk)
        attempts.before_retry = other.rollback
        with lock_timeout(LOCK_TIMEOUT_MS):
            response = _post(client, device, draft)

    assert attempts.count == 2
    assert response.status_code == 302
    assert messages_on(response.wsgi_request) == [("success", "Created IP addresses: 198.18.30.10/24, 198.18.31.10/24")]
    assert IPAddress.objects.get(address="198.18.30.10/24").assigned_object == first
    assert IPAddress.objects.get(address="198.18.31.10/24").assigned_object == second


@transactional_db_with_all_apps()
def test_lock_conflicts_on_both_attempts_give_the_try_again_answer_and_commit_no_row(client, attempts):
    device, _first, second = _two_rows("ip-retry-exhausted")
    client.force_login(make_superuser("ip-retry-exhausted-user"))
    draft = select_ip_rows(client, device, ROW_IDS, server_key=SERVER_KEY)

    with second_connection() as other:
        lock_row(other, Interface, second.pk)
        with lock_timeout(LOCK_TIMEOUT_MS):
            response = _post(client, device, draft)

    assert attempts.count == 2
    assert response.status_code == 302
    assert messages_on(response.wsgi_request) == [("error", TRY_AGAIN_MESSAGE)]
    assert not IPAddress.objects.filter(address__in=[f"{address}/24" for address, _, _ in ROWS]).exists()
    # Nothing committed, so the claimed rows are selected again for the next try.
    tab = ip_tab(client, device, server_key=SERVER_KEY)
    assert all(_checked(tab, row_id) for row_id in ROW_IDS)
