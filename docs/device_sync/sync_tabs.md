# Sync Tabs

The **LibreNMS Sync** page compares LibreNMS data with the selected NetBox Device or Virtual Machine. Refresh a tab to load current LibreNMS data before applying changes. A sync from the Interfaces or the IP Addresses tab needs JavaScript in the browser.

The Interfaces and Modules tables always fit the window. When the cells cannot wrap enough, the table hides its least important columns first (for example, LibreNMS ID and Description) and names them above the table. Widen the window to show them again.

Each tab remembers the **Per Page** size that you select, for your user and for that tab only. The tab saves a selected size only when it is different from the size that the tab uses at that time. A tab with no saved size uses your NetBox page size and follows later changes to it. If you select your NetBox page size on such a tab, the tab does not save it.

## Filters

The Interfaces, Cables, IP Addresses and VLANs tabs have a filter on the right of the sync buttons. The server filters all rows of the device before it makes the pages, so a match on another page shows too, and the row count reads "Showing x-y of N (filtered from M)".

- **Search** finds the rows where any column shows the text: the cell text, the selected option of a dropdown, and the status and action labels. It does not search tooltips or options that are not selected. Upper and lower case and extra spaces do not matter.
- **Sync state** shows the matching, the mismatched, or the not-in-NetBox rows. Each tab below says what these states mean for its rows. A row in no state shows only under **All sync states**.
- **Filters** opens fields for supported columns. **Search** also checks columns without a field, such as VRF and status on IP Addresses and status on VLANs. Search, Sync state and the column fields must all match.

Search submits the filters automatically 500 ms after your last input. Sync state submits the filters when you select a state. A filter does not replace the table while a sync, delete or save action of the tab runs, or while a dialog is open. The start of the action or the dialog stops a running filter. The search text then stays, and Enter applies it. A sync that loads the tab again also clears a search text that was not applied. **Sync state** shows the state of the shown rows again. Select **Apply** or press Enter to apply column filters. Enter in a filter field never starts a sync. **Clear filters** removes the filters of that tab.

The filters are part of the page URL. Paging, sorting, the page size, refreshing, syncing and the confirmation dialogs keep the filters of every tab. A refresh or a sync also keeps the page, or shows the last page when the page no longer exists. A new filter starts at the first page. These changes reset more:

- A switch to another LibreNMS server removes the filters and pages of every tab. It keeps the page sizes and the sorts.
- A change of the interface name field loads the page again with the same filters, at the first page of every tab.
- A page load (paging, a filter change or a name field change) loses the changes in the table that you did not submit. The Interfaces, IP Addresses and VLANs tabs keep the selected rows, and the Virtual Chassis member, the VRF or the VLAN groups of each row, until the next refresh of the tab.

A row that changes after the page loads, for example when you select another Virtual Chassis member, is marked **Changed since filtering**, because it can be outside the filter now. Change a filter or load the page again to filter again. A row selection belongs to the tab, so a filter change keeps the selected rows. Selected rows that the page does not show, on another page or outside the filter, stay selected: the notice above the table counts them, and **Sync Selected** includes them. On the Interfaces, IP Addresses and VLANs tabs, a selected row that changed must be selected again. If a selected row cannot be synced any more, the next sync names it and takes it off the selection. A change of the interface name field or of the ignored toggle starts with no rows selected.

A filter that is not valid, for example text longer than 256 characters, shows its errors in place of the table of that tab. A tab with no loaded data shows the errors and a **Clear filters** link. The other tabs and the sync actions work as usual.

A tab with no data loaded shows no filter, as it shows no sync buttons. The filters stay in the page URL, so a refresh shows the table with them.

## Interfaces

Available for Devices and Virtual Machines. This tab creates or updates interfaces and can synchronize descriptions, status, type, speed, VLAN assignments, MAC addresses, and MTU values.

Interface names can come from different LibreNMS fields. Type mappings control how LibreNMS interface types become NetBox interface types. The tab also handles LAG and parent relationships, NetBox-only interfaces, and Virtual Chassis member assignment.

A refresh needs the device's ports and port stack from LibreNMS. When the port stack has pairs, the refresh also needs the device OS, because the OS selects the name patterns that classify the pairs. If one of these is missing, the refresh fails and keeps no data. If only the ports of a linked OOB controller are missing, the tab shows the host interfaces with a notice. The tab applies the current port stack patterns each time it shows the data, so a pattern change needs no refresh.

A VID of an interface goes to the VLAN of the most specific VLAN group that has it, or else to the global VLAN. The VLAN dialog of the row changes the group, or selects **No Group (Global)**. The change applies when you save the dialog, to this row or to the same VLANs of every interface where the group is in scope, on every page and in every filter. Other interfaces keep their current selection. The plugin then looks for the VLAN only there. A VID can have no VLAN for two reasons: NetBox does not have the VLAN in that place, or several VLANs match and you did not select a group. The row then shows a warning and the sync writes the other values. The interface keeps its untagged VLAN, and it keeps a tagged VLAN that has this VID. When you cannot view every VLAN of the device's scope, the sync leaves the VLANs of the interface unchanged and says so.

A sync applies the change that the row showed when you selected it. A changed Virtual Chassis member or VLAN group compares the row again and clears its checkbox, so select the row again. **Bulk Edit VC Member** sets one member for every selected row, also on other pages, and these rows stay selected. You can also select rows that have no member yet, and give them one member with this button. A sync leaves out a selected row without a member and names it. When the interface, the LibreNMS row or a mapping changes after you selected the row, the row is not synced: the message names it, and the row shows its current state to select again. The **Sync** button of a row syncs only that row.

With **Auto-select related interfaces** on, a selected row also selects the rows that it needs: a sub-interface selects its parent, a member its aggregate or bridge, and an aggregate its members. The notice above the table counts these rows too when the page does not show them. A row that you clear stays cleared while a selected row needs it.

A LAG, parent or bridge link needs the other interface in NetBox. Sync both rows together, or sync the other row first. The sync writes the rest of the row without the link and names the missing interface. When the row of the missing interface cannot sync, the sync also gives the reason. For example, you must first select its Virtual Chassis member. A LAG link needs an aggregate with the type LAG, and a parent link needs a virtual interface. The sync gives a child this type with the link. It gives an aggregate this type only when it also writes the row of the aggregate. The sync refuses the link when the interface needs this type and you do not sync the aggregate, you exclude the type, an interface rule sets another type for it, or you cannot change the aggregate. An interface that already has the type gets the link, unless the same sync gives it another type.

The notes and buttons of a row follow a changed column choice when you close **Sync options**.

In the [filter](#filters), **Sync state** shows the interfaces that match NetBox, the interfaces with a different value in NetBox, or the interfaces that NetBox does not have. An ignored, ambiguous or incomplete row is in no state. The counts of ignored and NetBox-only interfaces describe the whole device, also under a filter.

A new row cannot sync when its name is already used by a NetBox interface that is bound to a different LibreNMS port. The row shows that port. If the port is another row in the table, sync that row first, then sync this row. If LibreNMS no longer reports the port (for example, after the device was rediscovered), the row shows **Rebind**. Rebind moves only the LibreNMS binding of that interface to the row's port. The interface keeps its name, IP addresses, and cables. Rebind is not offered while the OOB controller data is incomplete.

A row that already has an interface keeps the name of this interface when another interface uses the reported name. The row shows the name that it keeps, and the sync writes the other values. When LibreNMS reports the name of an unbound NetBox interface for two host ports of the same device, neither row can sync, because the name does not say which port the interface is. In a Virtual Chassis, a port without a member does not count.

## Cables

Available for Devices. This tab uses LibreNMS link data to create NetBox cable connections. Both devices and their interfaces should exist in NetBox first, so synchronize interfaces before cables.

The `librenms_id` custom field on interfaces improves matching when interface names differ between NetBox and LibreNMS.

A refresh reads the host links and ports together. A linked OOB controller has its own links and ports.
If either source fails, only that source's rows are blocked. A failed neighbour ports read blocks only
that neighbour's rows. Each notice names the source that failed. The tab reads its own ports, so it does
not need an Interfaces tab refresh.

The refresh reads serial sensors only when you can view a Console Server Port on the source device.
Each read checks this permission again, including serial rows with no NetBox port.
Serial rows need a valid sensor projection. A refresh with no sensor request removes old serial rows.
It does not show a warning when sensors were not requested.
The tab applies current serial naming rules each time it shows the snapshot. Remote-end picks belong to
you and to that snapshot. If the snapshot expires, refresh Cables before you pick a remote end.
Sync and remote-end creation use the same snapshot. Refresh Cables if an action needs port evidence
that the snapshot does not contain.

In the [filter](#filters), **Sync state** shows the rows whose cable NetBox has, directly or through a patch path; the rows whose cable goes to another port, or still needs the LibreNMS cable tag; and the rows whose cable NetBox does not have. A row whose cable state you cannot view, whose far end is not in NetBox, or that a rule or the breakout check refuses is in no state. A remote-end pick or a remote-end create also comes back to the same filters and page.

## IP Addresses

Available for Devices and Virtual Machines. This tab creates IP addresses and assigns them to matching interfaces. It can also create a missing interface before assigning an address. A GET compares the stored source with the current visible NetBox state. It does not store interface bindings.

A refresh reads the addresses, the ports and the device record from LibreNMS, and also the VRFs when a port is in a VRF. If one of these reads fails, the refresh fails and the tab shows no data. The table and the sync use the data of the last refresh, compared with NetBox as you can view it.

An [IP Mapping](../configuration/mappings.md#ip-mappings) keeps the addresses in a prefix out of the sync, for example the IPv6 link-local prefix `fe80::/10`. Such a row shows **Ignored** and cannot be synced. An address that NetBox already holds on the interface of the row still shows **Synced**.

**Set Primary IP** sets the NetBox Primary IP when the synchronized address matches the LibreNMS management address of the last refresh. Existing assignments or conflicting addresses require confirmation before they are changed.

When LibreNMS reports the address in a VRF, the row selects the NetBox VRF with the same route distinguisher, or else the same name. If no NetBox VRF has that route distinguisher or name, the row shows **+ VRF**. It creates the VRF with the LibreNMS name and route distinguisher, after a confirmation. It does not sync the address: every row in that VRF then selects the new VRF, and you sync them as usual.

In the [filter](#filters), **Sync state** shows the synced addresses, the addresses to update, or the addresses that NetBox does not have. An ignored address is in no state. **Set Primary IP** still selects the management address when the filter does not show it, and the notice above the table counts it.

## VLANs

Available for Devices. This tab creates VLANs reported by LibreNMS. Without a choice, a row uses the VLAN group with the most specific scope for the device among the groups that have the VID, or the global scope when no group has it. When several of these groups have an equally specific scope, the row offers no change until you select a group or **No Group (Global)**. When a row uses the global scope and several global VLANs have the VID, the row offers no change until you select a group.

Interface VLAN assignments are handled by the Interfaces tab rather than this tab.

A sync applies the change that the row showed when you selected it. A changed group compares the row again and clears its checkbox, so select the row again. A synced row keeps its group until the next refresh. A rename of an existing VLAN asks for a confirmation first. When the VLAN, the group, the LibreNMS row or the proposed name changes after you selected the row, or the selection is older than one hour, the row is not synced: the message names it, and the row shows its current state to select again. Without JavaScript, **Review choices** shows the changes of the ticked rows with their groups first, and nothing changes until you apply them there.

In the [filter](#filters), **Sync state** shows the VLANs that NetBox has with the same name, with another name, or does not have. A VLAN with an invalid or duplicate VID is in no state.

## Modules

Available for Devices. This tab compares LibreNMS physical inventory with NetBox module bays and installed modules. Module matching has additional mapping and inventory rules, so it is covered in the [Module Sync guide](module_sync.md).

The Modules refresh needs host inventory, ports and transceivers. A LibreNMS release without the
transceiver endpoint answers it with HTTP 404. The plugin then treats transceivers as not applicable,
and the refresh builds the rows from host inventory and ports. This is not a source failure.
If a linked OOB controller's inventory fails, host module rows remain available. A notice names each failed source. A host source failure clears
the table until a successful refresh. The tab and each module action apply current inventory rules to
the same source snapshot. Parent repair and OOB index offsets do not change the stored source facts.

Data-shape capture runs on a device outside a virtual chassis, or on the master of a virtual chassis:
a member that is not the master has no LibreNMS device of its own. Port compression
prunes only references that belong to the compressed device. Addresses of other members remain in the recording.
