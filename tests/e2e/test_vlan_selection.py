"""
The VLANs tab keeps its selection and its per-row VLAN groups in the user's server-side draft.

The device is linked to the stub's IOS XE recording, for which the stub serves VLANs 100 and 200. VLAN 100
exists in group A of the device's site, group B of the site is empty, and VLAN 200 exists nowhere. Each test
refreshes the tab, which starts an empty draft.
"""

from uuid import uuid4

import pytest
from playwright.sync_api import Page, expect

from .conftest import SERVER_KEY, NetBoxAPI, recording_device_id, refresh_tab

RECORDING = "iosxe-subinterfaces"
LIBRENMS_ID = recording_device_id(RECORDING)
TABLE = "#librenms-vlan-table"


@pytest.fixture(scope="module")
def vlan_device(netbox_api: NetBoxAPI, placement: dict):
    """Create a device linked to the IOS XE recording, group A with VLAN 100, and an empty group B."""
    run = uuid4().hex[:12]
    manufacturer = netbox_api.create("dcim/manufacturers", {"name": f"E2E VLAN {run}", "slug": f"e2e-vlan-{run}"})
    device_type = netbox_api.create(
        "dcim/device-types", {"manufacturer": manufacturer["id"], "model": f"E2E-VLAN-{run}", "slug": f"e2e-vlan-{run}"}
    )
    device = netbox_api.create(
        "dcim/devices",
        {
            "name": f"e2e-vlan-{run}",
            "device_type": device_type["id"],
            "role": placement["role"]["id"],
            "site": placement["site"]["id"],
            "custom_fields": {"librenms_id": {SERVER_KEY: LIBRENMS_ID}},
        },
    )
    groups = [
        netbox_api.create(
            "ipam/vlan-groups",
            {
                "name": f"e2e-vlan-{name}-{run}",
                "slug": f"e2e-vlan-{name}-{run}",
                "scope_type": "dcim.site",
                "scope_id": placement["site"]["id"],
            },
        )
        for name in ("a", "b")
    ]
    yield {"device": device, "groups": groups}
    netbox_api.delete(f"dcim/devices/{device['id']}")
    for group in groups:
        for vlan in netbox_api.list("ipam/vlans", group_id=group["id"]):
            netbox_api.delete(f"ipam/vlans/{vlan['id']}")
        netbox_api.delete(f"ipam/vlan-groups/{group['id']}")
    netbox_api.delete(f"dcim/device-types/{device_type['id']}")
    netbox_api.delete(f"dcim/manufacturers/{manufacturer['id']}")


def _row(page: Page, vid: int):
    return page.locator(f'{TABLE} tr[data-row-key="{vid}"]')


def _box(page: Page, vid: int):
    return _row(page, vid).locator('input[name="select"]')


def _choose_group(page: Page, vid: int, group: dict) -> None:
    page.evaluate(
        """([vid, group]) => {
            const row = [...document.querySelectorAll('tr[data-row-key]')].find(tr => tr.dataset.rowKey === vid);
            const select = row.querySelector('select[data-draft-choice="group"]');
            if (select.tomselect) select.tomselect.setValue(group); else {
                select.value = group;
                select.dispatchEvent(new Event('change', {bubbles: true}));
            }
        }""",
        [str(vid), f"group:{group['id']}"],
    )


@pytest.fixture
def vlan_tab(logged_in_page: Page, netbox_url: str, netbox_api: NetBoxAPI, vlan_device: dict):
    """Open the device's VLANs tab with fresh data: VLAN 100 in group A only, and a new draft."""
    group_a, group_b = vlan_device["groups"]
    for group in (group_a, group_b):
        for vlan in netbox_api.list("ipam/vlans", group_id=group["id"]):
            netbox_api.delete(f"ipam/vlans/{vlan['id']}")
    netbox_api.create("ipam/vlans", {"vid": 100, "name": "Stub VLAN 100", "group": group_a["id"]})
    page = logged_in_page
    page.goto(
        f"{netbox_url}/dcim/devices/{vlan_device['device']['id']}/librenms-sync/?tab=vlans&server_key={SERVER_KEY}"
    )
    refresh_tab(page, "vlans", "Refresh VLANs")
    expect(_row(page, 100)).to_have_count(1)
    page.wait_for_function("history.state && history.state.lnmsSync === true")
    return page


def test_a_group_choice_reads_the_row_again_compared_in_that_group(vlan_tab: Page, vlan_device: dict):
    page = vlan_tab
    _group_a, group_b = vlan_device["groups"]
    expect(_row(page, 100).locator('td[data-col="status"] button[name="sync_one"]')).to_have_count(0)

    with page.expect_response(lambda response: "/vlan-row/100/" in response.url):
        _choose_group(page, 100, group_b)

    # VLAN 100 is not in group B, so the row now offers to create it there.
    expect(_row(page, 100).locator('td[data-col="status"] button[name="sync_one"]')).to_have_count(1)
    expect(_row(page, 100).locator(f'option[value="group:{group_b["id"]}"][selected]')).to_have_count(1)


def test_the_submit_creates_the_vlan_in_the_chosen_group(vlan_tab: Page, netbox_api: NetBoxAPI, vlan_device: dict):
    page = vlan_tab
    _group_a, group_b = vlan_device["groups"]
    with page.expect_response(lambda response: "/vlan-row/200/" in response.url):
        _choose_group(page, 200, group_b)
    _box(page, 200).click()

    page.get_by_role("button", name="Sync Selected VLANs").click()

    expect(page.locator("#django-messages")).to_contain_text("VLANs synced")
    assert [vlan["vid"] for vlan in netbox_api.list("ipam/vlans", group_id=group_b["id"])] == [200]
    expect(_box(page, 200)).not_to_be_checked()


def test_a_group_choice_on_a_selected_row_asks_to_select_it_again(vlan_tab: Page, vlan_device: dict):
    page = vlan_tab
    group_a, _group_b = vlan_device["groups"]
    _box(page, 200).click()
    page.evaluate("librenmsSyncDraft.flush()")

    with page.expect_response(lambda response: "/vlan-row/200/" in response.url):
        _choose_group(page, 200, group_a)

    expect(_box(page, 200)).not_to_be_checked()
    expect(_row(page, 200)).to_have_attribute("data-evidence-changed", "true")


def test_an_invalid_filter_shows_the_hidden_selection_and_clear_empties_what_a_submit_writes(
    vlan_tab: Page, netbox_api: NetBoxAPI
):
    page = vlan_tab
    before = len(netbox_api.list("ipam/vlans", vid=200))
    _box(page, 200).click()
    page.evaluate("librenmsSyncDraft.flush()")

    # The search is longer than a filter takes: the tab shows no row, and says how many selected rows a submit writes.
    page.locator("#id_vlans_q").fill("x" * 300)
    expect(page.locator("#vlan-sync-content [data-filter-invalid]")).to_be_visible()
    notice = page.locator("#vlan-sync-content [data-hidden-selection]")
    expect(notice).to_be_visible()

    notice.locator("[data-clear-hidden]").click()
    expect(notice).to_be_hidden()
    with page.expect_response(lambda response: "/sync-vlans/" in response.url):
        page.get_by_role("button", name="Sync Selected VLANs").click()

    assert len(netbox_api.list("ipam/vlans", vid=200)) == before


def test_back_closes_the_rename_dialog_and_a_confirmed_rename_keeps_the_group(
    vlan_tab: Page, netbox_api: NetBoxAPI, vlan_device: dict
):
    page = vlan_tab
    group_a, _group_b = vlan_device["groups"]
    (vlan,) = netbox_api.list("ipam/vlans", group_id=group_a["id"])
    netbox_api.update(f"ipam/vlans/{vlan['id']}", {"name": "Renamed in NetBox"})
    page.reload()
    # A tab click replaces an earlier one that has no answer yet, so each tab must show to be in the history.
    page.locator("#cables-tab").click()
    expect(page.locator("#cables-tab.active")).to_be_visible()
    page.locator("#vlans-tab").click()
    expect(page.locator("#vlans-tab.active")).to_be_visible()
    # NetBox renders its own modal with the same ID after this one.
    dialog = page.locator("#htmx-modal").first
    _row(page, 100).locator('button[name="sync_one"]').click()
    expect(dialog).to_be_visible()

    page.go_back()

    expect(dialog).to_be_hidden()
    expect(page.locator("#cables-tab.active")).to_be_visible()
    page.go_forward()
    expect(page.locator("#vlans-tab.active")).to_be_visible()
    _row(page, 100).locator('button[name="sync_one"]').click()
    dialog.get_by_role("button", name="Apply all changes").click()

    expect(dialog).to_be_hidden()
    expect(_row(page, 100).locator('button[name="sync_one"]')).to_have_count(0)
    assert netbox_api.list("ipam/vlans", group_id=group_a["id"])[0]["name"] == "Stub VLAN 100"
