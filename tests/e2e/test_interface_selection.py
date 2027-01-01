"""
The Interfaces tab keeps its selection, its rows that other rows require, and its members in the user's server draft.

The device is linked to the stub's IOS XE recording: Po2.10 is a sub-interface of Po2, so a sync of Po2.10 takes Po2
along. Each test refreshes the tab, which starts an empty draft. The device starts with one interface, which no
LibreNMS port has, so the tab offers its NetBox-only dialog.
"""

from uuid import uuid4

import pytest
from playwright.sync_api import Locator, Page, expect

from .conftest import SERVER_KEY, NetBoxAPI, recorded, recording_device_id, refresh_tab

RECORDING = "iosxe-subinterfaces"
LIBRENMS_ID = recording_device_id(RECORDING)
TABLE = "#librenms-interface-table"
NETBOX_ONLY = "e2e-netbox-only"
# A recording that the stub of the compose stack serves, with a port that has a VLAN.
VLAN_LIBRENMS_ID = recording_device_id("nokia-timos-transceivers")
PORTS = {
    port["ifName"]: str(port["port_id"])
    for port in recorded(RECORDING, f"/api/v0/devices/{LIBRENMS_ID}/ports")["ports"]
}


@pytest.fixture(scope="module")
def interface_devices(request: pytest.FixtureRequest, netbox_api: NetBoxAPI, placement: dict):
    """Create a device linked to the IOS XE recording, as the master of a chassis with one more member."""

    def create(endpoint, data):
        """Create one object that the end of the module deletes, before the objects that it depends on."""
        created = netbox_api.create(endpoint, data)
        request.addfinalizer(lambda: netbox_api.delete(f"{endpoint}/{created['id']}"))
        return created

    run = uuid4().hex[:12]
    manufacturer = create("dcim/manufacturers", {"name": f"E2E Iface {run}", "slug": f"e2e-iface-{run}"})
    device_type = create(
        "dcim/device-types",
        {"manufacturer": manufacturer["id"], "model": f"E2E-IFACE-{run}", "slug": f"e2e-iface-{run}"},
    )
    devices = [
        create(
            "dcim/devices",
            {
                "name": f"e2e-iface-{run}-{position}",
                "device_type": device_type["id"],
                "role": placement["role"]["id"],
                "site": placement["site"]["id"],
                "custom_fields": {"librenms_id": {SERVER_KEY: LIBRENMS_ID} if position == 1 else None},
            },
        )
        for position in (1, 2)
    ]
    # NetBox does not delete the master of a chassis, so the chassis comes last and goes first.
    chassis = create("dcim/virtual-chassis", {"name": f"e2e-iface-{run}", "master": devices[0]["id"]})
    netbox_api.update(f"dcim/devices/{devices[1]['id']}", {"virtual_chassis": chassis["id"], "vc_position": 2})
    return devices


@pytest.fixture
def interface_page(logged_in_page: Page, netbox_url: str, netbox_api: NetBoxAPI, interface_devices: list[dict]) -> Page:
    """Open the Interfaces tab with fresh data and a new draft, and give the rows that the tests use a member."""
    for device in interface_devices:
        # NetBox does not delete an interface that is the parent of another one.
        interfaces = netbox_api.list("dcim/interfaces", device_id=device["id"])
        for interface in sorted(interfaces, key=lambda interface: interface["parent"] is None):
            netbox_api.delete(f"dcim/interfaces/{interface['id']}")
    first = interface_devices[0]
    netbox_api.create("dcim/interfaces", {"device": first["id"], "name": NETBOX_ONLY, "type": "virtual"})
    page = _refreshed_tab(logged_in_page, netbox_url, first)
    _give_the_rows_a_member(page, first)
    return page


@pytest.fixture
def vlan_page(logged_in_page: Page, netbox_url: str, netbox_api: NetBoxAPI, interface_devices: list[dict]):
    """Open the Interfaces tab of a device of its own that has a port with a VLAN."""
    like = interface_devices[0]
    device = netbox_api.create(
        "dcim/devices",
        {
            "name": f"{like['name']}-vlans",
            **{field: like[field]["id"] for field in ("device_type", "role", "site")},
            "custom_fields": {"librenms_id": {SERVER_KEY: VLAN_LIBRENMS_ID}},
        },
    )
    try:
        yield _refreshed_tab(logged_in_page, netbox_url, device)
    finally:
        netbox_api.delete(f"dcim/devices/{device['id']}")


def _refreshed_tab(page: Page, netbox_url: str, device: dict) -> Page:
    page.goto(
        f"{netbox_url}/dcim/devices/{device['id']}/librenms-sync/"
        f"?tab=interfaces&server_key={SERVER_KEY}&interface_name_field=ifName"
    )
    refresh_tab(page, "interfaces", "Refresh Interfaces")
    page.wait_for_function("history.state && history.state.lnmsSync === true")
    return page


def _give_the_rows_a_member(page: Page, device: dict) -> None:
    """Give the rows that the tests use the member *device*, and leave no row selected."""
    # Po2 is not a name of one member, so its rows wait for the user's choice.
    names = ("Po2", "Po2.10", "Po2.20")
    page.locator("#interface-sync-options > button").click()
    page.locator("#autoSelectLagMembers").uncheck()
    for name in names:
        _box(page, name).check()
    _choose_member_of_the_selected_rows(page, device)
    for name in names:
        expect(_member_select(page, name)).to_have_value(str(device["id"]))
        expect(_box(page, name)).to_be_checked()
        _box(page, name).uncheck()
    page.locator("#interface-sync-options > button").click()
    page.locator("#autoSelectLagMembers").check()
    page.locator("#interface-sync-options > button").click()
    page.evaluate("librenmsSyncDraft.flush()")


def _row(page: Page, name: str) -> Locator:
    return page.locator(f'{TABLE} tr[data-row-key="{PORTS[name]}"]')


def _box(page: Page, name: str) -> Locator:
    return _row(page, name).locator('input[name="select"]')


def _hidden(page: Page) -> Locator:
    return page.locator("#interface-sync-content [data-hidden-selection]")


def _dialog(page: Page) -> Locator:
    # NetBox renders its own modal with the same ID after this one.
    return page.locator("#htmx-modal").first


def _member_select(page: Page, name: str) -> Locator:
    return _row(page, name).locator('select[data-draft-choice="member"]')


def _choose_member_of_the_selected_rows(page: Page, device: dict) -> None:
    page.locator("#bulk-vc-member-button").click()
    _dialog(page).locator('select[name="member"]').select_option(str(device["id"]))
    _dialog(page).get_by_role("button", name="Apply").click()
    expect(_dialog(page)).to_be_hidden()


def _choose_member(page: Page, name: str, device: dict) -> None:
    """Choose the chassis member of one row, and wait until the page reads the row again."""
    with page.expect_response(lambda response: "/interface-row/" in response.url):
        _member_select(page, name).evaluate(
            """(select, value) => {
                if (select.tomselect) select.tomselect.setValue(value); else {
                    select.value = value;
                    select.dispatchEvent(new Event('change', {bubbles: true}));
                }
            }""",
            str(device["id"]),
        )
    expect(_box(page, name)).to_be_enabled()


def _show_only(page: Page, name: str) -> None:
    page.locator("#id_interfaces_q").fill(name)
    expect(page.locator(f"{TABLE} tbody tr")).to_have_count(1)


def _sync(page: Page) -> None:
    with page.expect_response(lambda response: "/sync-interfaces/" in response.url):
        page.get_by_role("button", name="Sync Selected Interfaces").click()


def _interfaces(netbox_api: NetBoxAPI, device: dict) -> dict[str, dict]:
    """Return the interfaces of *device* that a sync wrote, by name."""
    found = {interface["name"]: interface for interface in netbox_api.list("dcim/interfaces", device_id=device["id"])}
    found.pop(NETBOX_ONLY, None)
    return found


def test_a_hidden_required_row_is_counted_and_written(
    interface_page: Page, netbox_api: NetBoxAPI, interface_devices: list[dict]
):
    page = interface_page
    _show_only(page, "Po2.10")
    _box(page, "Po2.10").check()
    expect(_hidden(page).locator("[data-hidden-one]")).to_be_visible()

    _sync(page)

    expect(page.locator("#django-messages")).to_contain_text("synced")
    written = _interfaces(netbox_api, interface_devices[0])
    assert set(written) == {"Po2", "Po2.10"}
    assert written["Po2.10"]["parent"]["name"] == "Po2"
    # The written rows leave the selection.
    expect(_box(page, "Po2.10")).not_to_be_checked()
    expect(_hidden(page)).to_be_hidden()


def test_a_required_row_is_released_with_the_last_row_that_requires_it(interface_page: Page):
    page = interface_page
    _box(page, "Po2.10").check()
    _box(page, "Po2.20").check()
    expect(_box(page, "Po2")).to_be_checked()

    _box(page, "Po2.10").uncheck()
    page.evaluate("librenmsSyncDraft.flush()")
    expect(_box(page, "Po2")).to_be_checked()
    _box(page, "Po2.20").uncheck()

    expect(_box(page, "Po2")).not_to_be_checked()


def test_clear_leaves_no_hidden_row_for_the_submit(
    interface_page: Page, netbox_api: NetBoxAPI, interface_devices: list[dict]
):
    page = interface_page
    _show_only(page, "Po2.10")
    _box(page, "Po2.10").check()
    expect(_hidden(page)).to_be_visible()

    _hidden(page).locator("[data-clear-hidden]").click()
    expect(_hidden(page)).to_be_hidden()
    _sync(page)

    expect(page.locator("#django-messages .toast")).not_to_have_count(0)
    assert set(_interfaces(netbox_api, interface_devices[0])) == {"Po2.10"}


def test_the_option_counts_also_when_its_preference_was_not_saved(
    interface_page: Page, netbox_api: NetBoxAPI, interface_devices: list[dict]
):
    page = interface_page
    page.route("**/save-user-pref/", lambda route: route.fulfill(status=500, body=""))
    page.locator("#interface-sync-options > button").click()
    page.locator("#autoSelectLagMembers").uncheck()
    page.locator("#interface-sync-options > button").click()

    _box(page, "Po2.10").check()
    page.evaluate("librenmsSyncDraft.flush()")
    expect(_box(page, "Po2")).not_to_be_checked()
    _sync(page)

    expect(page.locator("#django-messages .toast")).not_to_have_count(0)
    assert set(_interfaces(netbox_api, interface_devices[0])) == {"Po2.10"}


def test_a_bulk_member_needs_no_saved_preference_and_a_changed_row_on_the_page_is_not_hidden(
    interface_page: Page, netbox_api: NetBoxAPI, interface_devices: list[dict]
):
    page = interface_page
    first, second = interface_devices
    page.route("**/save-user-pref/", lambda route: route.fulfill(status=500, body=""))
    page.locator("#interface-sync-options > button").click()
    page.locator("#autoSelectLagMembers").uncheck()
    page.locator("#interface-sync-options > button").click()
    _box(page, "Po2.10").check()
    _choose_member_of_the_selected_rows(page, second)
    expect(_member_select(page, "Po2.10")).to_have_value(str(second["id"]))

    # The changed choice takes the approval of a row that the page still shows.
    _box(page, "Po2.20").check()
    _choose_member(page, "Po2.20", second)
    expect(_box(page, "Po2.20")).not_to_be_checked()
    expect(_hidden(page)).to_be_hidden()
    _sync(page)

    expect(page.locator("#django-messages .toast")).not_to_have_count(0)
    # The option is off in the draft, so the sync takes no related row.
    assert (set(_interfaces(netbox_api, first)), set(_interfaces(netbox_api, second))) == (set(), {"Po2.10"})


def test_a_changed_member_takes_the_approval_and_the_bulk_dialog_keeps_it(
    interface_page: Page, netbox_api: NetBoxAPI, interface_devices: list[dict]
):
    page = interface_page
    first, second = interface_devices
    page.locator("#interface-sync-options > button").click()
    page.locator("#autoSelectLagMembers").uncheck()
    page.locator("#interface-sync-options > button").click()
    _box(page, "Po2.20").check()
    _choose_member(page, "Po2.20", second)
    expect(_box(page, "Po2.20")).not_to_be_checked()
    expect(_row(page, "Po2.20")).to_have_attribute("data-evidence-changed", "true")
    _box(page, "Po2.20").check()
    _box(page, "Po2.10").check()
    _show_only(page, "Po2.10")
    expect(_hidden(page).locator("[data-hidden-one]")).to_be_visible()

    _choose_member_of_the_selected_rows(page, second)
    expect(_member_select(page, "Po2.10")).to_have_value(str(second["id"]))
    expect(_box(page, "Po2.10")).to_be_checked()
    _sync(page)

    expect(page.locator("#django-messages .toast")).not_to_have_count(0)
    assert set(_interfaces(netbox_api, second)) == {"Po2.10", "Po2.20"}
    assert _interfaces(netbox_api, first) == {}


@pytest.mark.parametrize(
    "opener",
    [
        "#interface-type-help-open",
        "#relationship-diagnostics-open",
        "#bulk-vc-member-button",
        ".netbox-only-link",
    ],
)
def test_a_dialog_stays_open_during_a_read_of_the_tab_and_closes_with_back(interface_page: Page, opener: str):
    page = interface_page
    _come_back_from_the_cables_tab(page)
    _box(page, "Po2.10").check()
    page.locator(opener).click()
    _check_that_the_dialog_outlives_a_read_and_not_a_back(page)


def test_the_vlan_dialog_stays_open_during_a_read_of_the_tab_and_closes_with_back(vlan_page: Page):
    page = vlan_page
    _come_back_from_the_cables_tab(page)
    page.locator(f"{TABLE} .vlan-edit-btn").first.click()
    _check_that_the_dialog_outlives_a_read_and_not_a_back(page)


def _come_back_from_the_cables_tab(page: Page) -> None:
    page.locator("#cables-tab").click()
    expect(page.locator("#cables-tab.active")).to_be_visible()
    page.locator("#interfaces-tab").click()
    expect(page.locator("#interfaces-tab.active")).to_be_visible()


def _check_that_the_dialog_outlives_a_read_and_not_a_back(page: Page) -> None:
    expect(_dialog(page)).to_be_visible()

    with page.expect_response(lambda response: "tab=interfaces" in response.url and response.request.method == "GET"):
        page.evaluate("document.dispatchEvent(new CustomEvent('lnms-results-stale'))")
    page.evaluate("librenmsSyncDraft.flush()")
    expect(_dialog(page)).to_be_visible()

    page.go_back()

    expect(_dialog(page)).to_be_hidden()
    expect(page.locator("#cables-tab.active")).to_be_visible()
    expect(page.locator(".modal-backdrop")).to_have_count(0)
