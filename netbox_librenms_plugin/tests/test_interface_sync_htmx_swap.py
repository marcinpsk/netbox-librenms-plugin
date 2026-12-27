"""The interface sync and Rebind answer an htmx submit with their messages, not a redirect."""

import json
import re
from html import unescape
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from dcim.models import Interface
from django.urls import reverse
from virtualization.models import VMInterface

from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.tests.conftest import (
    configure_default_librenms_server,
    make_device,
    make_interface,
    make_superuser,
    make_vm,
)
from netbox_librenms_plugin.tests.interface_sync_post_helpers import (
    interface_tab,
    post_interface_sync,
    select_interfaces,
    submit_interfaces,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping
from netbox_librenms_plugin.tests.source_snapshot_helpers import seed_interfaces_snapshot

SERVER_KEY = "default"
FIRST_PORT = 5000
PORT_COUNT = 30


def _port(port_id, name):
    return {
        "port_id": port_id,
        "ifName": name,
        "ifDescr": name,
        "ifType": "ethernetCsmacd",
        "ifAdminStatus": "up",
        "ifSpeed": 1_000_000_000,
        "ifMtu": 1500,
        "ifPhysAddress": "",
        "ifAlias": "",
    }


def _ports():
    # Zero-padded names keep the table's name order equal to the port order.
    return [_port(FIRST_PORT + index, f"eth{index:02d}") for index in range(PORT_COUNT)]


def _seed(owner, ports):
    seed_interfaces_snapshot(owner, ports, server_key=SERVER_KEY)


def _url(name, owner, object_type, **query):
    # The tab posts to a URL that carries the page query, as the rendered form action does.
    return (
        reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs={"object_type": object_type, "object_id": owner.pk})
        + "?"
        + urlencode({"interface_name_field": "ifName", **query})
    )


def _sync(client, owner, *port_ids, htmx=True):
    """Select the rows and post the bulk sync with only the name and the state in the sync."""
    excluded = ("vlans", "mac_address", "description", "mtu", "speed", "type")
    return post_interface_sync(client, owner, port_ids, htmx=htmx, exclude_columns=excluded)


def _hidden_value(html, name):
    match = re.search(rf'<input type="hidden" name="{name}" value="([^"]*)">', html)
    return match.group(1) if match else None


@pytest.mark.django_db
class TestHtmxSync:
    """An htmx sync stays on the page: it answers its messages, and the page reads the tab again."""

    @pytest.fixture(autouse=True)
    def _server(self, settings):
        configure_default_librenms_server(settings)

    def test_the_form_posts_the_query_of_the_page_and_the_answer_moves_no_page(self, client):
        device = seed_mapping(make_device("htmx-sync-page"), SERVER_KEY, own=81)
        _seed(device, _ports())
        client.force_login(make_superuser("htmx-sync-page-user"))
        synced_port = FIRST_PORT + 12
        page_query = {"interfaces_page": "2", "interfaces_per_page": "10"}

        response = _sync(client, device, synced_port)
        tab = interface_tab(client, device, **page_query)
        html = tab.html

        assert response.status_code == 200
        assert not {"Location", "HX-Redirect", "HX-Refresh", "HX-Location"} & set(response.headers)
        assert "Selected interfaces synced successfully." in response.content.decode()
        assert "Showing 11-20 of 30" in html
        assert list(tab.rows) == [str(FIRST_PORT + index) for index in range(10, 20)]
        # The page state lives in the URL only, never in a hidden input the sync form would post.
        sync_form = re.search(r'<form[^>]*id="interface-sync-form".*?</form>', html, re.S).group(0)
        assert _hidden_value(sync_form, "interfaces_page") is None
        assert _hidden_value(sync_form, "interfaces_per_page") is None
        action = urlsplit(
            unescape(re.search(r'<form[^>]*id="interface-sync-form"[^>]*hx-post="([^"]*)"', html).group(1))
        )
        assert action.path == urlsplit(_url("sync_selected_interfaces", device, "device")).path
        assert page_query.items() <= dict(parse_qsl(action.query)).items()
        interface = Interface.objects.get(device=device, name="eth12")
        assert read_mapping(interface).own_id(SERVER_KEY) == synced_port

    def test_the_cache_transition_rides_on_the_answer(self, client, django_capture_on_commit_callbacks):
        device = seed_mapping(make_device("htmx-sync-transition"), SERVER_KEY, own=82)
        _seed(device, _ports())
        client.force_login(make_superuser("htmx-sync-transition-user"))

        with django_capture_on_commit_callbacks(execute=True):
            response = _sync(client, device, FIRST_PORT)

        transition = json.loads(response["X-LibreNMS-Cache-Transition"])
        assert transition["source_tab"] == "interfaces"
        assert json.loads(response["HX-Trigger"])["librenmsCacheChanged"] == transition

    def test_a_rejected_submit_reports_in_the_answer(self, client):
        device = seed_mapping(make_device("htmx-sync-empty"), SERVER_KEY, own=83)
        _seed(device, _ports())
        client.force_login(make_superuser("htmx-sync-empty-user"))

        response = _sync(client, device)

        assert response.status_code == 200
        assert "No interfaces selected for synchronization." in response.content.decode()
        assert not Interface.objects.filter(device=device).exists()

    def test_an_unknown_server_writes_nothing(self, client):
        device = seed_mapping(make_device("htmx-sync-server"), SERVER_KEY, own=84)
        _seed(device, _ports())
        client.force_login(make_superuser("htmx-sync-server-user"))

        tab = select_interfaces(client, device, [FIRST_PORT])

        response = submit_interfaces(client, device, tab, server_key="gone")

        assert response.status_code == 200
        assert "Selected LibreNMS server is no longer configured." in response.content.decode()
        assert not Interface.objects.filter(device=device).exists()

    def test_a_virtual_machine_syncs_its_own_interfaces(self, client):
        vm = seed_mapping(make_vm("htmx-sync-vm"), "default", own=501)
        _seed(vm, _ports())
        client.force_login(make_superuser("htmx-sync-vm-user"))

        response = _sync(client, vm, FIRST_PORT + 1)

        assert response.status_code == 200
        assert "Selected interfaces synced successfully." in response.content.decode()
        assert VMInterface.objects.filter(virtual_machine=vm, name="eth01").exists()

    def test_a_plain_submit_still_redirects(self, client):
        device = seed_mapping(make_device("htmx-sync-plain"), SERVER_KEY, own=85)
        _seed(device, _ports())
        client.force_login(make_superuser("htmx-sync-plain-user"))

        response = _sync(client, device, FIRST_PORT, htmx=False)

        assert response.status_code == 302
        assert "tab=interfaces" in response["Location"]


@pytest.mark.django_db
def test_an_htmx_rebind_answers_in_place(client, settings, django_capture_on_commit_callbacks):
    configure_default_librenms_server(settings)
    device = seed_mapping(make_device("htmx-rebind"), SERVER_KEY, own=86)
    interface = make_interface(device, "eth12")
    seed_mapping(interface, SERVER_KEY, own=8679, save=False)
    interface.save()
    _seed(device, _ports())
    client.force_login(make_superuser("htmx-rebind-user"))
    port_id = FIRST_PORT + 12

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            _url("rebind_interface_port", device, "device"),
            {"server_key": SERVER_KEY, "rebind_one": str(port_id), f"rebind_expected_port_{port_id}": "8679"},
            HTTP_HX_REQUEST="true",
        )

    assert response.status_code == 200
    assert f"is now bound to LibreNMS port {port_id}" in response.content.decode()
    assert 'name="rebind_one"' not in interface_tab(client, device, interfaces_page="2", interfaces_per_page="10").html
    interface.refresh_from_db()
    assert read_mapping(interface).own_id(SERVER_KEY) == port_id
    assert json.loads(response["HX-Trigger"])["librenmsCacheChanged"]["source_tab"] == "interfaces"
