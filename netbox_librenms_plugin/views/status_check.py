import logging

from dcim.models import Device
from django.contrib import messages
from django.db.models import BooleanField, Case, Value, When
from netbox.views import generic
from virtualization.models import VirtualMachine

from netbox_librenms_plugin.filtersets import DeviceStatusFilterSet, VMStatusFilterSet
from netbox_librenms_plugin.forms import (
    DeviceStatusFilterForm,
    VirtualMachineStatusFilterForm,
)
from netbox_librenms_plugin.identity_rule import storable_pks
from netbox_librenms_plugin.import_utils.disclosure import visible_pks
from netbox_librenms_plugin.mapping_owner import chassis_members, chassis_ownership
from netbox_librenms_plugin.server_mappings import (
    MalformedCustomFieldData,
    merged_pks,
    prefetch_mappings,
    read_mapping,
)
from netbox_librenms_plugin.tables.device_status import DeviceStatusTable
from netbox_librenms_plugin.tables.VM_status import VMStatusTable
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE, TransactionConflict, classify_conflict
from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin, LibreNMSGenericPermissionMixin

logger = logging.getLogger(__name__)


# A row whose discovery meets another operation's claim is Unknown (None), never "not found".
BUSY_CLAIM_MESSAGE = "Another operation is linking some of these objects. Refresh to see their status."
# A malformed member is not named: it can be a device that the viewer may not see.
MALFORMED_CHASSIS_MESSAGE = (
    "A virtual chassis member has malformed custom field data, so the mapping owner of its chassis is unknown."
)


def _mapping_readable(obj) -> bool:
    """Return whether the stored mapping of *obj* can be read; a malformed row fails only its own status."""
    try:
        read_mapping(obj)
    except MalformedCustomFieldData:
        return False
    return True


class DeviceStatusListView(LibreNMSGenericPermissionMixin, LibreNMSAPIMixin, generic.ObjectListView):
    """
    Check NetBox device status in LibreNMS.

    Shows NetBox devices with their LibreNMS status.
    """

    queryset = Device.objects.none()  # Start with empty queryset
    table = DeviceStatusTable
    filterset = DeviceStatusFilterSet
    filterset_form = DeviceStatusFilterForm
    template_name = "netbox_librenms_plugin/status_check.html"
    actions = {}
    title = "Device LibreNMS Status"

    def get_required_permission(self):
        """Return the NetBox permission required to view device status."""
        from utilities.permissions import get_permission_for_model

        return get_permission_for_model(Device, "view")

    def get_queryset(self, request):
        """Override get_queryset to return filtered devices and check LibreNMS status."""
        self.ownerships = {}
        self.unknown_chassis = set()
        # Only get devices if filters are applied
        if self.request.GET:
            queryset = (
                Device.objects.restrict(request.user, "view")
                .select_related("device_type__manufacturer")
                .prefetch_related(
                    "site",
                    "location",
                    "rack",
                )
            )

            # Create a list to store device IDs and their status
            device_status_map = {}
            lookup_errors = set()
            busy = False

            # Apply filters
            queryset = self.filterset(self.request.GET, queryset=queryset).qs

            # Check LibreNMS status for each device
            devices = prefetch_mappings(queryset)
            storable, merged = storable_pks(request.user, Device, [device.pk for device in devices]), None
            merged = None
            self._read_chassis_ownerships(devices)
            for device in devices:
                if device.virtual_chassis_id in self.unknown_chassis:
                    # No owner is decided, so discovery does not run on any member.
                    continue
                ownership = self.ownerships.get(device.virtual_chassis_id)
                if ownership is not None and (ownership.owner is None or ownership.owner.pk != device.pk):
                    # The row shows the chassis outcome; discovery runs only on the mapping owner.
                    continue
                try:
                    # The client is built here, so a configuration error gets the answer of a failed lookup.
                    if merged is None:
                        # A malformed row, or a chassis with one, would fail this read for every row, so it stays out.
                        readable = [
                            listed
                            for listed in devices
                            if listed.virtual_chassis_id not in self.unknown_chassis and _mapping_readable(listed)
                        ]
                        merged = merged_pks(readable, self.librenms_api.server_key)
                    librenms_id, lookup_error = self.resolve_librenms_id(
                        device, store=device.pk in storable, merged=device.pk in merged
                    )
                    if lookup_error is not None:
                        # A row that is not this object was found, so the status stays unknown.
                        lookup_errors.add(lookup_error.message)
                        continue
                    device_status_map[device.pk] = bool(librenms_id)
                except TransactionConflict:
                    device_status_map[device.pk] = None
                    busy = True
                except Exception as exc:
                    if classify_conflict(exc):
                        # The discovery write rolled back, so the status stays unknown.
                        lookup_errors.add(TRY_AGAIN_MESSAGE)
                        continue
                    device_status_map[device.pk] = False

            for error in sorted(lookup_errors):
                messages.error(self.request, error)
            if busy:
                messages.warning(self.request, BUSY_CLAIM_MESSAGE)

            # Annotate the queryset with the status values
            case_when = []
            for device_id, status in device_status_map.items():
                case_when.append(When(pk=device_id, then=Value(status)))

            queryset = queryset.annotate(
                librenms_status=Case(*case_when, default=Value(None), output_field=BooleanField())
            )

            return queryset

        return Device.objects.none()

    def _read_chassis_ownerships(self, devices):
        """Set the ownership of each chassis of *devices*; a chassis with a malformed member gets none."""
        # One member query serves every listed chassis.
        for chassis_id, (master_id, members) in chassis_members(devices).items():
            try:
                # The merge read of the list reads every member, so each one is read here first.
                for member in members:
                    # nosemgrep: mapping-read-loop-needs-prefetch  # noqa: ERA001  # chassis_members prefetches them
                    read_mapping(member)
                self.ownerships[chassis_id] = chassis_ownership(master_id, members)
            except MalformedCustomFieldData:
                # A malformed member leaves only its own chassis without an owner.
                self.unknown_chassis.add(chassis_id)
        if self.unknown_chassis:
            messages.error(self.request, MALFORMED_CHASSIS_MESSAGE)

    def get_table(self, data, request, bulk_actions=True):
        """Return the status table with the mapping ownership of each listed chassis."""
        table = super().get_table(data, request, bulk_actions)
        table.ownerships = self.ownerships
        table.unknown_chassis = self.unknown_chassis
        owner_pks = {ownership.owner.pk for ownership in self.ownerships.values() if ownership.owner is not None}
        # A row names the chassis master only when the user may view it.
        table.visible_owner_pks = frozenset(visible_pks(Device, owner_pks, request.user))
        return table


class VMStatusListView(LibreNMSGenericPermissionMixin, LibreNMSAPIMixin, generic.ObjectListView):
    """Check the status of virtual machines in NetBox against LibreNMS."""

    queryset = VirtualMachine.objects.select_related("cluster", "site")
    table = VMStatusTable
    filterset = VMStatusFilterSet
    filterset_form = VirtualMachineStatusFilterForm
    template_name = "netbox_librenms_plugin/status_check.html"
    actions = {}
    title = "Virtual Machine LibreNMS Status"

    def get_required_permission(self):
        """Return the NetBox permission required to view VM status."""
        from utilities.permissions import get_permission_for_model

        return get_permission_for_model(VirtualMachine, "view")

    def get_queryset(self, request):
        """Return VMs annotated with their LibreNMS status."""
        if self.request.GET:
            queryset = VirtualMachine.objects.restrict(request.user, "view").select_related("cluster", "site")

            # Create a list to store VM IDs and their status
            vm_status_map = {}
            lookup_errors = set()
            busy = False

            # Apply filters
            queryset = self.filterset(self.request.GET, queryset=queryset).qs

            # Check LibreNMS status for each VM
            vms = prefetch_mappings(queryset)
            storable = storable_pks(request.user, VirtualMachine, [vm.pk for vm in vms])
            for vm in vms:
                try:
                    librenms_id, lookup_error = self.resolve_librenms_id(vm, store=vm.pk in storable)
                    if lookup_error is not None:
                        # A row that is not this object was found, so the status stays unknown.
                        lookup_errors.add(lookup_error.message)
                        continue
                    vm_status_map[vm.pk] = bool(librenms_id)
                except TransactionConflict:
                    vm_status_map[vm.pk] = None
                    busy = True
                except Exception as exc:
                    if classify_conflict(exc):
                        # The discovery write rolled back, so the status stays unknown.
                        lookup_errors.add(TRY_AGAIN_MESSAGE)
                        continue
                    vm_status_map[vm.pk] = False

            for error in sorted(lookup_errors):
                messages.error(self.request, error)
            if busy:
                messages.warning(self.request, BUSY_CLAIM_MESSAGE)

            # Annotate the queryset with the status values
            case_when = []
            for vm_id, status in vm_status_map.items():
                case_when.append(When(pk=vm_id, then=Value(status)))

            queryset = queryset.annotate(
                librenms_status=Case(*case_when, default=Value(None), output_field=BooleanField())
            )

            return queryset

        return VirtualMachine.objects.none()
