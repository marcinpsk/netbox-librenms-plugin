import logging
from collections import Counter
from dataclasses import dataclass

from dcim.models import Device
from django.contrib import messages
from django.db.models import Case, CharField, Value, When
from django.urls import reverse
from netbox.views import generic
from virtualization.models import VirtualMachine

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin.assessment.mapping_lifecycle import (
    LinkState,
    link_state_without_matching,
    read_link_assessment,
)
from netbox_librenms_plugin.constants import PERM_CHANGE_PLUGIN
from netbox_librenms_plugin.filtersets import DeviceStatusFilterSet, VMStatusFilterSet
from netbox_librenms_plugin.import_utils.disclosure import visible_pks
from netbox_librenms_plugin.forms import (
    DeviceStatusFilterForm,
    VirtualMachineStatusFilterForm,
)
from netbox_librenms_plugin.import_utils.disclosure import visible_named_label
from netbox_librenms_plugin.mapping_owner import chassis_members, chassis_ownership
from netbox_librenms_plugin.matching import CANDIDATE_LABELS, Deadline
from netbox_librenms_plugin.server_mappings import MalformedCustomFieldData, prefetch_mappings, read_mapping
from netbox_librenms_plugin.tables.device_status import DeviceStatusTable
from netbox_librenms_plugin.tables.VM_status import VMStatusTable
from netbox_librenms_plugin.views.mixins import LibreNMSAPIMixin, LibreNMSGenericPermissionMixin

logger = logging.getLogger(__name__)

# One request matches the unlinked rows of its page for at most this long.
STATUS_MATCH_DEADLINE_SECONDS = 15
# A row state that only the other rows of the page decide: two rows propose one LibreNMS ID.
AMBIGUOUS = "ambiguous"
_UNCHECKED = frozenset({LinkState.UNREACHABLE.value, LinkState.NOT_CHECKED.value})
# A malformed member is not named: it can be a device that the viewer may not see.
MALFORMED_CHASSIS_MESSAGE = (
    "A virtual chassis member has malformed custom field data, so the mapping owner of its chassis is unknown."
)


@dataclass(frozen=True)
class LinkRow:
    """What one unlinked row of the visible page shows: the state, the match, and the offered token."""

    state: str
    librenms_id: int | None = None
    hostname: str | None = None
    matched_by: str | None = None
    owner_label: str | None = None
    token: str | None = None
    refusal: str | None = None


class _StatusListMixin(LibreNMSGenericPermissionMixin, LibreNMSAPIMixin):
    """Show the stored link of every filtered row, and match the unlinked rows of the visible page."""

    template_name = "netbox_librenms_plugin/status_check.html"
    actions = {}
    model = None
    # The mapping ownership of each listed chassis, keyed by chassis ID; the device list fills it.
    ownerships = {}
    # The chassis whose mapping owner is unknown: a member holds malformed custom field data.
    unknown_chassis = frozenset()

    def get_required_permission(self):
        """Return the NetBox permission required to view the list."""
        from utilities.permissions import get_permission_for_model

        return get_permission_for_model(self.model, "view")

    def _filtered(self, queryset):
        """Return the filtered rows, annotated with their stored link state on the server; LibreNMS is not asked."""
        queryset = self.filterset(self.request.GET, queryset=queryset).qs
        self._rows = prefetch_mappings(queryset)
        # A server without a usable configuration leaves every status unknown, as a failed lookup does.
        server_key = self._render_server_key()
        states = (
            {} if server_key is None else {row.pk: link_state_without_matching(row, server_key) for row in self._rows}
        )
        return queryset.annotate(
            librenms_status=Case(
                *(
                    When(pk__in=[pk for pk, found in states.items() if found is state], then=Value(state.value))
                    for state in (LinkState.LINKED, LinkState.REFUSED, LinkState.MERGED)
                ),
                default=Value(None),
                output_field=CharField(),
            )
        )

    def get_table(self, data, request, bulk_actions=True):
        """Return the configured table, with the match of each unlinked row of its page."""
        table = super().get_table(data, request, bulk_actions)
        # Each row links the sync page on the server that the list checked.
        table.server_key = self._render_server_key()
        table.link_rows = (
            self._link_rows(request, [row.record for row in table.page.object_list])
            if request.GET and self._render_server_key() is not None
            else {}
        )
        return table

    def _holds_own_mapping(self, record):
        """Return whether *record* is outside a chassis, or is the mapping owner of its chassis."""
        if getattr(record, "virtual_chassis_id", None) in self.unknown_chassis:
            # No owner is decided, so no member is matched.
            return False
        ownership = self.ownerships.get(getattr(record, "virtual_chassis_id", None))
        return ownership is None or (ownership.owner is not None and ownership.owner.pk == record.pk)

    def _link_rows(self, request, page):
        """Match the unlinked rows of *page* in table order until the deadline, and report the rows not checked."""
        api = self.librenms_api
        candidates = [record for record in page if record.librenms_status is None and self._holds_own_mapping(record)]
        changeable = set()
        # One scope query for the whole page, so the query count does not depend on how many rows match.
        if page and request.user.has_perm(PERM_CHANGE_PLUGIN):
            changeable = set(
                self.model.objects.restrict(request.user, "change")
                .filter(pk__in=[record.pk for record in page])
                .values_list("pk", flat=True)
            )
        deadline = Deadline(STATUS_MATCH_DEADLINE_SECONDS)
        assessments = {}
        for record in prefetch_mappings(candidates):
            context = intent.context_for(request.user, record, api.server_key) if record.pk in changeable else None
            assessments[record.pk] = read_link_assessment(record, api, context, deadline=deadline)
        matched = Counter(
            assessment.match.librenms_id for assessment in assessments.values() if assessment.state is LinkState.MATCH
        )
        rows = {pk: self._link_row(request, assessment, matched) for pk, assessment in assessments.items()}
        unchecked = sum(row.state in _UNCHECKED for row in rows.values())
        if unchecked:
            messages.warning(
                request,
                f"{unchecked} of {len(rows)} unlinked objects on this page were not checked against LibreNMS. "
                "Reload the page to try again. If the same rows stay unchecked, filter the list down to fewer objects.",
            )
        return rows

    @staticmethod
    def _link_row(request, assessment, matched):
        match = assessment.match
        if match is None:
            return LinkRow(assessment.state.value)
        state, token = assessment.state.value, assessment.offer.token if assessment.offer is not None else None
        if assessment.state is LinkState.MATCH and matched[match.librenms_id] > 1:
            state, token = AMBIGUOUS, None
        owner_label = visible_named_label(assessment.owner, request.user) if assessment.owner is not None else None
        return LinkRow(
            state=state,
            librenms_id=match.librenms_id,
            hostname=match.hostname or match.sysname,
            matched_by=CANDIDATE_LABELS[match.candidate],
            owner_label=owner_label,
            token=token,
            refusal=assessment.refusal,
        )

    def get_extra_context(self, request):
        """
        Return the target of the link forms, which the Link controls of every page post to.

        The forms do not depend on the offers of this page: htmx swaps a later page or a quick search
        result in as a table only, also into the empty list that a GET without filters renders.
        """
        context = super().get_extra_context(request)
        if not request.user.has_perm(PERM_CHANGE_PLUGIN) or (server_key := self._render_server_key()) is None:
            return context
        return {
            **context,
            "link_selected_url": reverse(
                "plugins:netbox_librenms_plugin:link_selected", kwargs={"object_type": self.model._meta.model_name}
            ),
            "link_server_key": server_key,
        }


class DeviceStatusListView(_StatusListMixin, generic.ObjectListView):
    """
    Check NetBox device status in LibreNMS.

    Shows NetBox devices with their LibreNMS status.
    """

    queryset = Device.objects.none()  # Start with empty queryset
    model = Device
    table = DeviceStatusTable
    filterset = DeviceStatusFilterSet
    filterset_form = DeviceStatusFilterForm
    title = "Device LibreNMS Status"

    def get_queryset(self, request):
        """Return the filtered devices with their stored link state; a list without filters is empty."""
        self.ownerships = {}
        self.unknown_chassis = set()
        if not self.request.GET:
            return Device.objects.none()
        queryset = self._filtered(
            Device.objects.restrict(request.user, "view")
            .select_related("device_type__manufacturer")
            .prefetch_related("site", "location", "rack")
        )
        self._read_chassis_ownerships(self._rows)
        return queryset

    def _read_chassis_ownerships(self, devices):
        """Set the ownership of each chassis of *devices*; a chassis with a malformed member gets none."""
        # One member query serves every listed chassis.
        for chassis_id, (master_id, members) in chassis_members(devices).items():
            try:
                # The ownership reads every member, so each one is read here first.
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


class VMStatusListView(_StatusListMixin, generic.ObjectListView):
    """Check the status of virtual machines in NetBox against LibreNMS."""

    queryset = VirtualMachine.objects.select_related("cluster", "site")
    model = VirtualMachine
    table = VMStatusTable
    filterset = VMStatusFilterSet
    filterset_form = VirtualMachineStatusFilterForm
    title = "Virtual Machine LibreNMS Status"

    def get_queryset(self, request):
        """Return the filtered VMs with their stored link state; a list without filters is empty."""
        if not self.request.GET:
            return VirtualMachine.objects.none()
        return self._filtered(VirtualMachine.objects.restrict(request.user, "view").select_related("cluster", "site"))
