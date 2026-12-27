# Initial Setup

## Initial Setup

1. [Configure Custom Field](../configuration/custom_field.md)
    - Set up the `librenms_id` custom field for optimal device matching
    - This ensures reliable device identification between NetBox and LibreNMS

2. [Configure Mappings](../configuration/mappings.md)
    - Review and set up interface type mappings before synchronization
    - Create specific mappings for your network equipment types
    - Pay attention to speed-based mappings for accurate interface types

3. [Configure Platform Mappings](../configuration/mappings.md#platform-mappings) (optional)
    - Map LibreNMS OS strings to NetBox Platform objects
    - Ensures correct platform assignment during device import and sync

4. [Multi-Server Configuration](../configuration/multi_server_configuration.md)
    - Configure multiple LibreNMS instances in your NetBox configuration
    - Switch between different LibreNMS servers through the web interface
    - Maintain backward compatibility with single-server configurations

## Module Sync

[Module Sync Guide](../device_sync/module_sync.md) - Synchronize physical inventory from LibreNMS to NetBox modules

[Mappings Guide](../configuration/mappings.md) - Configure Interface, Platform, Device Type, Module Type, Module Bay, and Location mappings

[Rules & Patterns Guide](../configuration/rules_and_patterns.md) - Configure Normalization, Inventory, Carrier Auto-Install, and Port Stack LAG behavior

## Device Import

[Device Import Guide](../device_import/overview.md) - Import devices from LibreNMS into NetBox

1. Search for devices using flexible filters (location, type, OS, hostname, sysname)
2. Validate import prerequisites (Site, Device Type, Device Role)
3. Configure missing mappings or select from suggestions
4. Import devices individually or in bulk
5. Automatic Virtual Chassis creation for stackable switches

The Device Import feature automatically sets the `librenms_id` custom field, enabling all other plugin features.

> **Rack Position Assignment:** Imported devices can be assigned to racks without specific rack unit (U) positions. After import, assign U positions through the "Non racked" section of each rack. The [NetBox Reorder Rack plugin](https://github.com/minitriga/netbox-reorder-rack) simplifies this workflow.

## Device Synchronization

### Devices

> **Note:** If you imported devices using the [Device Import feature](../device_import/overview.md), the `librenms_id` is already set and will be used automatically. The steps below apply to devices added to NetBox manually.

1. Ensure devices have either:
    - Primary IP configured
    - Valid DNS name (set on the Primary IP)
    - hostname (that matches LibreNMS hostname)
2. Open the **LibreNMS Sync** tab. When LibreNMS has a matching device, the page shows it; click **Link**
   to store its `librenms_id`. The device and VM status lists link many objects at once with **Link
   selected**. See [Link a device or virtual machine](../configuration/custom_field.md#link-a-device-or-virtual-machine).

### Virtual Chassis

LibreNMS treats a Virtual Chassis as one logical device. The master of the virtual chassis holds the `librenms_id` custom field of the chassis, and the plugin finds the chassis in LibreNMS from the primary IP or the name of the master. Set a master on each virtual chassis, give it a primary IP, and leave `librenms_id` empty on all other members. See [Virtual chassis](../configuration/custom_field.md#virtual-chassis).

For best results, align chassis member positions with interface naming patterns. For example, if switch 1 has interfaces like `eth1/0/1` and switch 2 has `eth2/0/1`, the plugin can auto-detect the correct member for each interface. Always verify the member selection before running bulk synchronization.

## Interface Management

1.  Verify Before Sync
    - Review interface mappings indicated by the icons (🔗 shows a mapping is configured)
    - Check speed and type matches
    - Confirm member assignments for virtual chassis
2. Exclude columns to exclude from interface sync
    - Sync only the values you want to sync
    - The plugin remembers your choices in the **Sync options** menu for your user, across page loads and syncs. This applies to the Interfaces tab and to the IP Addresses tab (**Set Primary IP** and **Create missing interfaces**). **Reset to defaults** restores the factory settings.
3. Sync VLANs first to ensure that VLANs are created in NetBox before syncing interfaces, allowing for proper VLAN assignments. Use the VLAN tab on the device sync page to create VLANs from LibreNMS data.
4. Selecting a row selects what that row depends on
    - With "Auto-select related interfaces" on, checking a sub-interface also checks its parent, and that parent's aggregate, and so on up the chain
    - Checking an aggregate also checks its members, and checking a member also checks its aggregate or bridge
    - A row that you clear stays cleared while a selected row needs it
    - A related row on another page is selected too; the banner above the table counts it
5. Your selection is kept while you page through the table
    - A banner above the table counts the rows selected on other pages, with a control to clear them
    - Every selected row is submitted when you sync, not just the rows on the page you are looking at

## Cable Management

1. Preparation
    - Ensure devices are properly identified in both systems
    - Link each unlinked standalone device and each unlinked virtual chassis master to its LibreNMS device: confirm **Link** on its LibreNMS Sync page, or select the devices on the status list and click **Link selected**. A chassis member has no Link of its own: its sync page links the master. Opening the sync page only proposes a match; it does not set the `librenms_id` custom field. A device that is already linked keeps its mapping
    - Remote Device and Remote interface need to be found in NetBox for cable creation to work
    - Check Device and Interface naming

## VLAN Management

1. Preparation
    - Configure VLAN Groups in NetBox if you want scoped VLAN assignment (e.g., per-site or per-rack groups)
    - The plugin resolves VLAN groups using a scope hierarchy: Rack → Location → Site → SiteGroup → Region → Global
2. Review the VLANs tab on the device sync page
    - Select the appropriate VLAN Group for each VLAN, or let the plugin auto-select based on scope
    - A warning icon appears when a VID does not exist in the selected VLAN group.
3. Sync selected VLANs to create or update them in NetBox

## Best Practices

1. Regular Maintenance
    - Periodically review and update interface mappings
    - Keep custom fields current


## Optimization
    - DNS lookup time can slow response of the API call to LibreNMS
