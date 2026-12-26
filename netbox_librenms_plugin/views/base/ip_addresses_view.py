import json
import logging

from dcim.models import Device
from django.contrib import messages
from django.core.exceptions import BadRequest
from django.http import Http404
from django.utils import timezone
from django.views import View
from django_tables2.utils import AttributeDict

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.selection_draft import DraftConflict
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, request_actor_id
from netbox_librenms_plugin.sync_filters import parse_table_filters
from netbox_librenms_plugin.sync_rows import (
    IP_DRAFT,
    RESULTS_STALE_EVENT,
    ROW_STALE_EVENT,
    VRF_CHOICE,
    ip_row_html,
    ip_rows,
    ip_table,
    management_assignments,
    read_ip_assessment,
    seed_management_rows,
)
from netbox_librenms_plugin.sync_view_scope import VRF_UNAVAILABLE, SyncViewScope, parse_vrf_id
from netbox_librenms_plugin.tables.ipaddresses import IPAddressTable
from netbox_librenms_plugin.utils import (
    resolve_create_missing_interfaces,
    resolve_set_primary_ip,
)
from netbox_librenms_plugin.views.base.draft_views import (
    DraftClearView,
    DraftCommandView,
    DraftRowView,
    DraftSelectionView,
)
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
)

from netbox_librenms_plugin.assessment.ip_addresses import shown_vrf_id


logger = logging.getLogger(__name__)


class BaseIPAddressTableView(LibreNMSPermissionMixin, LibreNMSAPIMixin, NetBoxObjectPermissionMixin, CacheMixin, View):
    """Base view for synchronizing IP address information from LibreNMS."""

    partial_template_name = "netbox_librenms_plugin/_ipaddress_sync_content.html"

    def get_object(self, pk):
        return self.page_object_or_404(self.model, pk=pk)

    def _prepare_context(self, request, obj, server_key):
        """Return the tab context of the stored snapshot, or None when there is no snapshot to show."""
        snapshot = source_cache.read(obj, Resource.IP_ADDRESSES, server_key)
        if snapshot is None:
            return None
        try:
            return self._snapshot_context(request, obj, snapshot, server_key)
        except source_cache.SourceChanged:
            return None

    def _snapshot_context(self, request, obj, snapshot, server_key):
        """Return the tab context of one snapshot, assessed for the request user and selected by the user's draft."""
        source_cache.require_current(obj, Resource.IP_ADDRESSES, server_key, snapshot, user=request.user)
        draft = IP_DRAFT.open(request, obj, server_key, snapshot)
        cleared = draft.cleared
        assessment = ip_rows(request, obj, server_key, snapshot, draft.entries())
        if not seed_management_rows(request, assessment, draft):
            # Another request changed the new draft first, so the tab shows the draft as it is now.
            draft = IP_DRAFT.open(request, obj, server_key, snapshot)
            assessment = ip_rows(request, obj, server_key, snapshot, draft.entries())
        cache_ttl = source_cache.remaining_ttl(obj, Resource.IP_ADDRESSES, server_key, snapshot=snapshot)
        cache_expiry = timezone.now() + timezone.timedelta(seconds=cache_ttl) if cache_ttl else None
        table, filters, filtered_from = ip_table(request, obj, server_key, assessment, draft)

        return {
            "table": table,
            "filters": filters,
            # The row count before the filter, shown only while a filter narrows the table.
            "filtered_from": filtered_from,
            # The data refresh replaced a draft that had rows, so the page says the selection is gone.
            "selection_cleared": cleared,
            # The number of selected rows that the page does not show, which the submit takes too.
            "hidden_selected": int(table.attrs["data-draft-hidden"]),
            # The draft of the table without the table, for a page that shows no row (an invalid filter).
            "draft_attrs": AttributeDict(
                {name: value for name, value in table.attrs.items() if name.startswith("data-")}
            ),
            "object": obj,
            "cache_expiry": cache_expiry,
            "server_key": server_key,
            "set_primary_ip": resolve_set_primary_ip(request),
            "create_missing_interfaces": resolve_create_missing_interfaces(request),
            # Donor "Move IP to winner" candidates (empty unless this device carries a
            # _migrated_to marker for server_key); drives the migrated-mode action card.
            "movable_ips": self._movable_ips_for_migration(request, obj, server_key),
        }

    def _empty_context(self, request, obj, server_key, migration_server_key):
        """
        Return the tab context without a table.

        The set-primary-IP and create-missing switches keep their state, and the donor's move card
        stays: its moves are NetBox operations that never read LibreNMS.
        """
        return {
            "table": None,
            "object": obj,
            "cache_expiry": None,
            "server_key": server_key,
            "set_primary_ip": resolve_set_primary_ip(request),
            "create_missing_interfaces": resolve_create_missing_interfaces(request),
            "movable_ips": self._movable_ips_for_migration(request, obj, migration_server_key),
        }

    @staticmethod
    def _movable_ips_for_migration(request, obj, server_key):
        """
        List the donor's IPs that the user may move to the winner (empty unless migrated).

        The scope lists viewable addresses on the donor's own viewable interfaces. Gated on the
        marker so a non-migrated device pays no extra query.

        Args:
            request (HttpRequest): The request of the user who reads the tab.
            obj (Device | VirtualMachine): The candidate donor object.
            server_key (str | None): The LibreNMS server key for the migration marker.

        Returns:
            list[dict[str, int | str]]: The movable IP candidates, or an empty list.
        """
        if not isinstance(obj, Device) or not read_mapping(obj).migrated_to(server_key or "default"):
            return []
        return SyncViewScope.for_request(request.user, obj).movable_ips()

    def get_context_data(self, request, obj):
        """Get the context data for the IP address sync view."""
        # The filters show their errors also when no snapshot is cached.
        filters = parse_table_filters(request.GET, IPAddressTable)
        # Read the snapshot of ?server_key; a key that no longer resolves renders an empty table, never the default's.
        scoped, unresolved = self.resolve_get_render_server_key(request)
        server_key = None if unresolved else scoped or self._render_server_key()
        context = self._prepare_context(request, obj, server_key) if server_key is not None else None
        if context is None:
            context = self._empty_context(request, obj, scoped, scoped)
        context.setdefault("filters", filters)
        return context

    def post(self, request, pk):
        """Refresh the IP snapshot from LibreNMS and render the tab."""
        obj = self.get_object(pk)
        # Rebind the API to the POSTed server, so the stored link and acquisition use the server of the tab.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            # rebind_api_for_server() returned None to avoid building a missing/misconfigured
            # default client; reading the lazy `librenms_api` property here would reconstruct it
            # and can raise (a 500 on this HTMX error path). Use the already-cached client's key.
            active_server_key = self.active_server_key
            # render_sync_partial injects the migrated-donor context (resolved from the active
            # session key, since the POSTed key is now known-invalid) so a stale server_key can't
            # silently re-enable IP sync on a migrated donor.
            return self.render_sync_partial(
                request,
                obj,
                active_server_key,
                {"ip_sync": self._empty_context(request, obj, None, active_server_key)},
            )

        plan = source_cache.authorized_plan(request, obj, server_key=server_key, resources=[Resource.IP_ADDRESSES])
        coordinator = SyncCacheConsistency.for_refresh(plan, request)
        if self.stored_librenms_id(obj, server_key) is None:
            # A failed refresh must not leave an older snapshot to act on.
            source_cache.delete_planned(plan)
            error_message = self.not_linked_message(server_key)
        else:
            result = source_cache.refresh(request, plan)
            snapshot = result.snapshot
            error_message = None
            if result.error:
                logger.warning("Failed to fetch IP addresses from LibreNMS: %s", result.error)
                error_message = "Failed to fetch IP addresses from LibreNMS."

        if error_message is not None:
            messages.error(request, error_message)
            coordinator.mark_refresh_failure(
                SyncTab.IP_ADDRESSES,
                server_key,
                actor_id=request_actor_id(request),
            )
            return self.render_sync_partial(
                request, obj, server_key, {"ip_sync": self._empty_context(request, obj, server_key, server_key)}
            )

        snapshot_cached = coordinator.mark_refresh_outcome(
            SyncTab.IP_ADDRESSES,
            server_key,
            actor_id=request_actor_id(request),
        )
        try:
            context = self._snapshot_context(request, obj, snapshot, server_key)
        except source_cache.SourceChanged:
            coordinator.mark_refresh_failure(SyncTab.IP_ADDRESSES, server_key, actor_id=request_actor_id(request))
            messages.error(request, source_cache.IDENTITY_CHANGED)
            return self.render_sync_partial(
                request, obj, server_key, {"ip_sync": self._empty_context(request, obj, server_key, server_key)}
            )
        if snapshot_cached:
            messages.success(request, "IP address data refreshed successfully.")
        else:
            # The rows below come from this refresh and are rendered, so the message must not
            # claim there is nothing to show. Only the snapshot write failed, and a sync posts
            # against that snapshot, so say what the user has to do before syncing.
            messages.error(
                request,
                "IP address data could not be cached. The rows shown come from this refresh only "
                "and will not survive a reload. Refresh again before syncing; see server logs for details.",
            )
        return self.render_sync_partial(request, obj, server_key, {"ip_sync": context})


class IPSelectionView(DraftSelectionView):
    """Set the absolute selection state of IP rows in the user's draft."""

    draft_tab = IP_DRAFT


class IPClearView(DraftClearView):
    """Clear the selection of the IP rows that the page does not show, in the user's draft."""

    draft_tab = IP_DRAFT


class IPChoiceView(DraftCommandView):
    """Store the VRF that the user chose for one IP row, then name the row for the page to read again."""

    draft_tab = IP_DRAFT

    def post(self, request, object_type, pk):
        """Store ``value`` ("" is Global, else a VRF pk) as the VRF of the IP row ``row``."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        draft_id, expected_revision = self.draft_version(request.POST)
        shown = self.shown(request)
        row_key = self.canonical_row_key(request.POST.get("row"))
        vrf_id = parse_vrf_id(request.POST.get("value"))
        if (draft := self.draft(request, obj, server_key, snapshot)) is None:
            return self.conflict()
        rows = read_ip_assessment(request, obj, snapshot, server_key).rows
        row = next((row for row in rows if row["row_id"] == row_key), None)
        if row is None or row.get("view_block") is not None:
            raise Http404("No current IP row with a VRF choice has this key.")
        # A hidden and a missing VRF give the same answer.
        if vrf_id is not None and vrf_id not in {vrf.pk for vrf in row["vrfs"]}:
            raise Http404(VRF_UNAVAILABLE)
        # The VRF that the row shows without a choice is no choice: the row then follows a later suggestion.
        value = None if vrf_id == shown_vrf_id(row) else "" if vrf_id is None else str(vrf_id)
        try:
            draft.choose(draft_id, expected_revision, row_key, VRF_CHOICE, value)
        except DraftConflict:
            return self.conflict()
        return self.acknowledge(draft, shown, {ROW_STALE_EVENT: {"key": row_key}})


class IPManagementView(DraftCommandView):
    """Select the management rows that Set Primary IP takes in the user's draft, or clear them."""

    draft_tab = IP_DRAFT

    def post(self, request, object_type, pk):
        """Select the management rows with the shown ``evidence`` when ``selected`` is ``on``; else clear them."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        draft_id, expected_revision = self.draft_version(request.POST)
        shown = self.shown(request)
        selected = request.POST.get("selected")
        if selected not in ("on", "off"):
            raise BadRequest("Set Primary IP is on or off.")
        # The page sends the evidence it showed for the management rows; only that evidence is approved.
        evidence = self._parse_shown_evidence(request, obj, server_key) if selected == "on" else {}
        if (draft := self.draft(request, obj, server_key, snapshot)) is None:
            return self.conflict()
        rows = ip_rows(request, obj, server_key, snapshot, draft.entries()).rows
        try:
            draft.assign(draft_id, expected_revision, management_assignments(rows, selected == "on", evidence))
        except DraftConflict:
            return self.conflict()
        return self.acknowledge(draft, shown, {RESULTS_STALE_EVENT: None})

    def _parse_shown_evidence(self, request, obj, server_key):
        """
        Return the token of each management row that the page showed: ``{row_key: token}`` as JSON.

        Raises:
            BadRequest: The body is not such a JSON object, or a token is not one of its row.

        """
        try:
            data = json.loads(request.POST.get("evidence"))
        except (TypeError, ValueError):
            raise BadRequest("The shown evidence is not JSON.") from None
        if not isinstance(data, dict):
            raise BadRequest("The shown evidence is not a JSON object.")
        return {
            self.canonical_row_key(key): self.row_evidence(request, obj, server_key, key, token)
            for key, token in data.items()
        }


class IPRowView(DraftRowView):
    """Answer one IP row as the tab's table renders it, for the page's row read."""

    draft_tab = IP_DRAFT

    def row_html(self, *args):
        """Return the ``<tr>`` of the IP row, or None when no current row has the key."""
        return ip_row_html(*args)
