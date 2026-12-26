from django.contrib import messages
from django.core.exceptions import BadRequest
from django.http import Http404
from django.template.loader import render_to_string
from django.utils import timezone
from django.views import View

from netbox_librenms_plugin import confirmation_intent, source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.vlans import VLANCreate, VLANUpdate, assess, choice_group
from netbox_librenms_plugin.selection_draft import DraftConflict
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, request_actor_id
from netbox_librenms_plugin.sync_filters import filter_sync_table, parse_table_filters
from netbox_librenms_plugin.sync_rows import ROW_STALE_EVENT, ROWS_TEMPLATE, DraftTab, draft_context
from netbox_librenms_plugin.tables.vlans import LibreNMSVLANTable
from netbox_librenms_plugin.utils import build_migrated_context, normalize_vlan_vid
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
    VlanAssignmentMixin,
)

# Sentinel so _get_error_context can tell an *explicit* server_key=None (stale-server
# branch — must be preserved) apart from an omitted arg (fall back to session server).
_SERVER_KEY_UNSET = object()

# The draft choice that holds the scope of a row, as a choice value of ``assessment.vlans``.
GROUP_CHOICE = "group"


def _is_vlan_row_key(value):
    """Return whether *value* is the key of a VLAN row: its canonical VID as text."""
    vid = normalize_vlan_vid(value) if isinstance(value, str) else None
    return vid is not None and str(vid) == value


VLAN_DRAFT = DraftTab(
    tab=SyncTab.VLANS,
    variant="vlans",
    resource=Resource.VLANS,
    policy=confirmation_intent.RoutePolicy(
        frozenset(
            (confirmation_intent.Resource.VLAN, action, confirmation_intent.Role.PRIMARY)
            for action in (VLANCreate.ACTION, VLANUpdate.ACTION)
        )
    ),
    is_row_key=_is_vlan_row_key,
    operation_key=lambda operation: str(operation.identity.vid),
    key_field="row_key",
    row_label=lambda key: f"VLAN {key}",
    command_routes={
        "data-selection-url": "vlan_selection",
        "data-choice-url": "vlan_selection_choice",
        "data-clear-url": "vlan_selection_clear",
    },
    row_route="vlan_row",
)


def chosen_scopes(entries):
    """Return the scope choice of each row of the draft *entries* that has one, by row key."""
    return {key: entry.choices[GROUP_CHOICE] for key, entry in entries.items() if GROUP_CHOICE in entry.choices}


class VLANRowsMixin(VlanAssignmentMixin):
    """Assess the VLAN rows of a device as the tab, the row read and the submit all read them."""

    def vlan_scope(self, request, obj):
        """Return the VLAN groups in the scope of *obj* that the user may view, and the visible VLANs by VID."""
        user = self.vlan_scope_user(request)
        groups = self.get_vlan_groups_for_device(obj, user=user)
        return groups, self._build_vlan_lookup_maps(groups, user=user)["vid_to_vlans"]

    def vlan_rows(self, request, obj, server_key, snapshot, choices, scope):
        """
        Return the assessed rows of the snapshot, each in the scope that *choices* gives for it.

        ``row_key`` is the canonical VID as text, or None for a row without a usable VID. ``operation`` is what
        selecting the row approves, or None when the row offers nothing; ``evidence_token`` is its
        confirmation-intent token for the request user, the subject and the server, or "".

        Args:
            request (HttpRequest): The request; its user is the actor.
            obj (Device): The subject of the sync page.
            server_key (str): The LibreNMS server of the snapshot.
            snapshot (SourceSnapshot): The stored VLAN snapshot.
            choices (Mapping[str, str]): The scope choices by row key; another row takes the automatic scope.
            scope (tuple): The result of :meth:`vlan_scope`.

        """
        groups, vlans = scope
        rows = assess(
            snapshot,
            subject=obj,
            groups=groups,
            vlans=vlans,
            context=confirmation_intent.context_for(request.user, obj, server_key),
            choices={int(key): choice for key, choice in choices.items()},
        ).rows
        for row in rows:
            token = row.pop("confirmation_intent")
            row["row_key"] = str(row["vlan_id"]) if row["vlan_id"] is not None else None
            row["operation"] = row["operation"] if token else None
            row["evidence_token"] = token or ""
        return rows

    @staticmethod
    def vlan_table(obj, server_key, groups):
        """Return the function that builds the tab's table of VLAN rows."""
        migrated = bool(build_migrated_context(obj, server_key).get("migrated_to_marker"))

        def build_table(rows):
            table = LibreNMSVLANTable(rows, vlan_groups=groups)
            table.migrated_to_marker = migrated
            return table

        return build_table


class BaseVLANTableView(
    VLANRowsMixin, LibreNMSAPIMixin, LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, CacheMixin, View
):
    """
    Build the VLAN synchronization table.

    Fetches LibreNMS VLAN data and compares with NetBox.
    """

    model = None  # To be defined in subclasses
    partial_template_name = "netbox_librenms_plugin/_vlan_sync_content.html"

    def get_object(self, pk):
        """Retrieve the object (Device or VirtualMachine)."""
        return self.page_object_or_404(self.model, pk=pk)

    def post(self, request, pk):
        """Handle POST request to fetch and cache LibreNMS VLAN data."""
        obj = self.get_object(pk)

        # Rebind the API to the POSTed server BEFORE resolving librenms_id, so the id
        # (and the VLAN fetch/cache below) resolve against the right server in a
        # multi-server tab refresh rather than the session/default one.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            # rebind_api_for_server() returned None precisely to avoid constructing a missing/
            # misconfigured default client, so don't touch the lazy `librenms_api` property here —
            # it would reconstruct LibreNMSAPI() and can raise, turning this HTMX error path into a
            # 500. Read the already-cached client's key (else "default").
            active_server_key = self.active_server_key
            # Pass server_key=None explicitly so the fragment doesn't silently fall back to
            # the session/default server (which would re-render with the wrong server selected
            # and let the next retry sync VLANs against the wrong LibreNMS instance).
            # Resolve the marker under the session/active server key — NOT the POSTed key, which
            # failed to rebind (stale/unconfigured) and would miss the marker entirely. render_sync_partial
            # always injects the migrated-context flags so the donor keeps its migration controls.
            return self.render_sync_partial(
                request,
                obj,
                active_server_key,
                {
                    "vlan_sync": self._get_error_context(
                        obj, "Selected LibreNMS server is no longer configured.", server_key=None
                    )
                },
            )

        plan = source_cache.authorized_plan(request, obj, server_key=server_key, resources=[Resource.VLANS])
        coordinator = SyncCacheConsistency.for_refresh(plan, request)
        self.librenms_id = self.stored_librenms_id(obj, server_key)
        if self.librenms_id is None:
            # A failed refresh on a previously-synced device must not leave a stale VLAN table to act on.
            source_cache.delete_planned(plan)
            error_message = self.not_linked_message(server_key)
        else:
            result = source_cache.refresh(request, plan)
            error_message = result.error and f"Failed to fetch VLANs: {result.error}"

        if error_message is not None:
            coordinator.mark_refresh_failure(
                SyncTab.VLANS,
                server_key,
                actor_id=request_actor_id(request),
            )
            messages.error(request, error_message)
            return self.render_sync_partial(
                request,
                obj,
                server_key,
                {"vlan_sync": self._get_error_context(obj, error_message, server_key=server_key)},
            )

        snapshot_cached = coordinator.mark_refresh_outcome(
            SyncTab.VLANS,
            server_key,
            actor_id=request_actor_id(request),
        )
        try:
            context = self.get_vlan_context(request, obj, server_key, snapshot=result.snapshot)
        except source_cache.SnapshotUnavailable:
            coordinator.mark_refresh_failure(SyncTab.VLANS, server_key, actor_id=request_actor_id(request))
            notice = "VLAN data could not be cached. Refresh again before syncing."
            messages.error(request, notice)
            return self.render_sync_partial(
                request, obj, server_key, {"vlan_sync": self._get_error_context(obj, notice, server_key=server_key)}
            )
        except source_cache.SourceChanged:
            coordinator.mark_refresh_failure(SyncTab.VLANS, server_key, actor_id=request_actor_id(request))
            messages.error(request, source_cache.IDENTITY_CHANGED)
            return self.render_sync_partial(
                request,
                obj,
                server_key,
                {"vlan_sync": self._get_error_context(obj, source_cache.IDENTITY_CHANGED, server_key=server_key)},
            )
        if snapshot_cached:
            messages.success(request, "VLAN data refreshed successfully.")
        else:
            messages.error(
                request,
                "VLAN data could not be cached, so the tab has no snapshot to show. "
                "Refresh again; see server logs for details.",
            )

        return self.render_sync_partial(request, obj, server_key, {"vlan_sync": context})

    def get_vlan_context(self, request, obj, server_key=None, *, snapshot=None):
        """
        Build context for VLAN sync table.

        Args:
            request (HttpRequest): The current request.
            obj (Device | VirtualMachine): The NetBox object to synchronize.
            server_key (str | None): The selected LibreNMS server key. Resolve it from the request if None.
            snapshot (SourceSnapshot | None): The acquired source receipt. None reads the bound cache.

        Returns:
            dict: Context with:
                - ``vlan_table``: LibreNMSVLANTable instance.
                - ``vlan_groups``: QuerySet of available VLAN groups.
                - ``hidden_ipam_permissions``: IPAM view permissions the caller is missing.

        """
        vlan_table = None
        # The filters show their errors also when no snapshot is cached.
        filters = parse_table_filters(request.GET, lambda rows: LibreNMSVLANTable(rows, vlan_groups=[]))
        # The tab gate checks the object's own view permission only, and the table serialises VLAN
        # ids plus each group's id and name, so read IPAM as the caller.
        vlan_scope_user = self.vlan_scope_user(request)

        # Get cached data (scoped to the POST-resolved server when provided, else the GET-query
        # server on a page render — without the rebind a non-default-server tab reads the default
        # cache and renders empty after a successful refresh). Mirrors modules_view.get_context_data.
        unresolved = False
        if server_key is None:
            # GET render: rebind + scope the VLAN-cache read to ?server_key (shared helper) so a
            # non-default-server tab reads that server's cache, not the default's.
            server_key, unresolved = self.resolve_get_render_server_key(request)
            # No buildable client means no valid server scope, so the "default" placeholder of
            # resolve_get_render_server_key does not apply.
            if not unresolved and self._render_server_key() is None:
                server_key = None
        # Honour the POST-resolved server when provided; otherwise use the shared degrading resolver
        # (not a bare getattr on the lazy librenms_api property): on a missing/misconfigured default
        # the property raises KeyError/ValueError, which would 500 the VLAN tab on GET.
        server_key = server_key or self._render_server_key()
        if unresolved or server_key is None:
            # A server that no longer resolves, or no usable server, has no snapshot to read: its VLANs
            # may still be cached until TTL, but they are not live data.
            vlan_groups = self.get_vlan_groups_for_device(obj, user=vlan_scope_user)
            unscoped_groups = (
                vlan_groups
                if vlan_scope_user is None or vlan_scope_user.is_superuser
                else self.get_vlan_groups_for_device(obj)
            )
            return {
                "object": obj,
                "vlan_table": None,
                "filters": filters,
                "vlan_groups": vlan_groups,
                "last_fetched": None,
                "cache_expiry": None,
                "server_key": server_key,
                "hidden_ipam_permissions": self.hidden_vlan_permissions(
                    [obj], vlan_scope_user, unscoped_groups=unscoped_groups
                ),
                "vlan_scope_incomplete": self.vlan_scope_is_incomplete(
                    [obj],
                    vlan_scope_user,
                    scoped_groups=vlan_groups,
                    unscoped_groups=unscoped_groups,
                ),
            }
        if snapshot is not None:
            source_cache.require_cached(obj, Resource.VLANS, server_key, snapshot, user=request.user)
        else:
            snapshot = source_cache.read(obj, Resource.VLANS, server_key, user=request.user)
        cached_vlans = snapshot.value(Resource.VLANS, "vlans") if snapshot is not None else None
        last_fetched = snapshot.finished_at if snapshot is not None else None

        # Get available VLAN groups for this device
        vlan_groups = self.get_vlan_groups_for_device(obj, user=vlan_scope_user)
        unscoped_groups = (
            vlan_groups
            if vlan_scope_user is None or vlan_scope_user.is_superuser
            else self.get_vlan_groups_for_device(obj)
        )

        filtered_from = None
        draft_state = {}
        # `is not None` (not a bare truthiness check): an empty list is a valid successful refresh
        # (a device with no VLANs) and must still render an empty table — a truthy check would skip
        # construction and make a VLAN-less device look like it never loaded.
        if cached_vlans is not None:
            draft = VLAN_DRAFT.open(request, obj, server_key, snapshot)
            entries = draft.entries()
            scope = (vlan_groups, self._build_vlan_lookup_maps(vlan_groups, user=vlan_scope_user)["vid_to_vlans"])
            rows = self.vlan_rows(request, obj, server_key, snapshot, chosen_scopes(entries), scope)
            VLAN_DRAFT.show_selection(request, obj, server_key, rows, entries)
            # The comparison ran over every row, so duplicate and invalid VIDs describe the whole device.
            vlan_table, filters, filtered_from = filter_sync_table(
                request, rows, self.vlan_table(obj, server_key, vlan_groups)
            )
            vlan_table.configure(request)
            VLAN_DRAFT.bind(vlan_table, request, obj, server_key, draft, filters)
            draft_state = draft_context(vlan_table, VLAN_DRAFT.take_cleared(request, draft))

        # Calculate cache TTL
        cache_ttl = source_cache.remaining_ttl(obj, Resource.VLANS, server_key, snapshot=snapshot)
        cache_expiry = timezone.now() + timezone.timedelta(seconds=cache_ttl) if cache_ttl else None

        return {
            "object": obj,
            "vlan_table": vlan_table,
            "filters": filters,
            # The row count before the filter, shown only while a filter narrows the table.
            "filtered_from": filtered_from,
            **draft_state,
            "vlan_groups": vlan_groups,
            "last_fetched": last_fetched,
            "cache_expiry": cache_expiry,
            "server_key": server_key,
            "hidden_ipam_permissions": self.hidden_vlan_permissions(
                [obj], vlan_scope_user, unscoped_groups=unscoped_groups
            ),
            "vlan_scope_incomplete": self.vlan_scope_is_incomplete(
                [obj],
                vlan_scope_user,
                scoped_groups=vlan_groups,
                unscoped_groups=unscoped_groups,
            ),
        }

    def _get_error_context(self, obj, error_message, server_key=_SERVER_KEY_UNSET):
        """
        Build the template context for the VLAN error fragment.

        Keep the fragment's ``server_key`` on the POST-resolved server so a retry/action after an
        error targets the same scope. An explicit ``server_key=None`` (the stale-server branch) is
        preserved as-is — using ``or`` here would treat it as falsey and silently fall back to the
        session server, re-rendering the fragment on the wrong (still-configured) server. Only an
        *omitted* server_key falls back.

        Args:
            obj (Device | VirtualMachine): The object being synced.
            error_message (str): The error message to display in the fragment.
            server_key: POST-resolved server key; the ``_SERVER_KEY_UNSET`` sentinel means "omitted"
                and falls back to the session server (an explicit None is preserved as-is).

        Returns:
            dict: The render context for the VLAN error fragment.

        """
        resolved = getattr(self.librenms_api, "server_key", None) if server_key is _SERVER_KEY_UNSET else server_key
        # The fragment renders the same group list as the table, so scope it the same way. This
        # path takes no request, so read the one bound on the view.
        vlan_scope_user = self.vlan_scope_user()
        vlan_groups = self.get_vlan_groups_for_device(obj, user=vlan_scope_user)
        unscoped_groups = (
            vlan_groups
            if vlan_scope_user is None or vlan_scope_user.is_superuser
            else self.get_vlan_groups_for_device(obj)
        )
        return {
            "object": obj,
            "error_message": error_message,
            "vlan_table": None,
            "vlan_groups": vlan_groups,
            "server_key": resolved,
            "hidden_ipam_permissions": self.hidden_vlan_permissions(
                [obj], vlan_scope_user, unscoped_groups=unscoped_groups
            ),
            "vlan_scope_incomplete": self.vlan_scope_is_incomplete(
                [obj],
                vlan_scope_user,
                scoped_groups=vlan_groups,
                unscoped_groups=unscoped_groups,
            ),
        }


class _VLANDraftView(VLANRowsMixin):
    """A draft view of the VLANs tab, which only a device has."""

    draft_tab = VLAN_DRAFT

    def subject(self, request, object_type, pk):
        """Resolve the request as ``DraftView.subject`` does."""
        if object_type != "device":
            raise Http404("Only a device has a VLANs tab.")
        return super().subject(request, object_type, pk)


class VLANSelectionView(_VLANDraftView, DraftSelectionView):
    """Set the absolute selection state of VLAN rows in the user's draft."""


class VLANClearView(_VLANDraftView, DraftClearView):
    """Clear the selection of the VLAN rows that the page does not show, in the user's draft."""


class VLANChoiceView(_VLANDraftView, DraftCommandView):
    """Store the scope that the user chose for one VLAN row, then name the row for the page to read again."""

    def post(self, request, object_type, pk):
        """Store ``value`` (a choice value: ``global`` or ``group:<pk>``) as the scope of the VLAN row ``row``."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        draft_id, expected_revision = self.draft_version(request.POST)
        shown = self.shown(request)
        row_key = self.canonical_row_key(request.POST.get("row"))
        value = request.POST.get("value")
        try:
            group = choice_group(value)
        except ValueError:
            raise BadRequest("The VLAN group choice is not valid.") from None
        if (draft := self.draft(request, obj, server_key, snapshot)) is None:
            return self.conflict()
        groups, vlans = self.vlan_scope(request, obj)
        # A hidden and a missing group give the same answer.
        if group is not None and group not in {visible.pk for visible in groups}:
            raise Http404("No VLAN group of this device that you can view has this ID.")
        rows = self.vlan_rows(request, obj, server_key, snapshot, {}, (groups, vlans))
        row = next((row for row in rows if row["row_key"] == row_key), None)
        if row is None:
            raise Http404("No current VLAN row has this key.")
        # The scope that the row shows without a choice is no choice: the row then follows a later match.
        choice = None if value == row["scope"] else value
        try:
            draft.choose(draft_id, expected_revision, row_key, GROUP_CHOICE, choice)
        except DraftConflict:
            return self.conflict()
        return self.acknowledge(draft, shown, {ROW_STALE_EVENT: {"key": row_key}})


class VLANRowView(_VLANDraftView, DraftRowView):
    """Answer one VLAN row as the tab's table renders it, for the page's row read."""

    def row_html(self, request, obj, server_key, snapshot, draft, row_key):
        """Return the ``<tr>`` of the VLAN row, also when a filter or the page leaves it out, or None."""
        entries = draft.entries()
        scope = self.vlan_scope(request, obj)
        rows = self.vlan_rows(request, obj, server_key, snapshot, chosen_scopes(entries), scope)
        row = next((row for row in rows if row["row_key"] == row_key), None)
        if row is None:
            return None
        VLAN_DRAFT.show_selection(request, obj, server_key, [row], entries)
        table = self.vlan_table(obj, server_key, scope[0])([row])
        table.configure(request)
        return render_to_string(ROWS_TEMPLATE, {"rows": table.rows}, request=request)
