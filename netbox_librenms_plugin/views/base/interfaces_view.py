import logging
from functools import partial

from django.contrib import messages
from django.template.loader import render_to_string
from django.utils import timezone
from django.views import View

from netbox_librenms_plugin import confirmation_intent, source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.interfaces import (
    InterfaceChoices,
    InterfaceRowSync,
    assess_interfaces,
    plan_interface_rows,
    snapshot_port_ids,
)
from netbox_librenms_plugin.interface_diff import interface_enabled_from_port, project_row, row_sync_state
from netbox_librenms_plugin.interface_rules import interface_rules_for_request
from netbox_librenms_plugin.interface_rows_cache import (
    cached_rows,
    netbox_fingerprint,
    permission_fingerprint,
    permission_scope,
    rows_key,
)
from netbox_librenms_plugin.interface_relationships import (
    build_relationship_maps,
    relationship_context,
    relationship_diagnostics_report,
    resolve_relationship_row,
)
from netbox_librenms_plugin.interface_state import load_interface_state, shown_foreign_ports
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.required_rows import RowRequirements, requirement_edges
from netbox_librenms_plugin.server_mappings import port_holders
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, request_actor_id
from netbox_librenms_plugin.sync_filters import filter_sync_table, parse_table_filters, show_ignored_interfaces
from netbox_librenms_plugin.sync_rows import ROWS_TEMPLATE, DraftTab, draft_context
from netbox_librenms_plugin.utils import (
    build_migrated_context,
    get_interface_name_field,
    get_interface_port_identity_sets,
    interface_sync_options_menu,
)
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    VlanAssignmentMixin,
)

logger = logging.getLogger(__name__)

# The draft choice that holds the pk of a row's Virtual Chassis member, as text.
MEMBER_CHOICE = "member"
# The draft choice that holds the VLAN scopes of a row: the choice value of ``assessment.vlans`` by VID, as text.
VLANS_CHOICE = "vlans"


def _is_interface_row_key(value):
    """Return whether *value* is the key of an interface row: its canonical LibreNMS port ID as text."""
    port_id = normalize_librenms_port_id(value) if isinstance(value, str) else None
    return port_id is not None and str(port_id) == value


INTERFACE_DRAFT = DraftTab(
    tab=SyncTab.INTERFACES,
    variant="interfaces",
    resource=Resource.INTERFACES,
    policy=confirmation_intent.RoutePolicy(
        frozenset({(InterfaceRowSync.RESOURCE, InterfaceRowSync.ACTION, confirmation_intent.Role.PRIMARY)})
    ),
    is_row_key=_is_interface_row_key,
    operation_key=lambda operation: str(operation.identity.port_id),
    key_field="row_key",
    row_label=lambda key: f"LibreNMS port {key}",
    command_routes={
        "data-selection-url": "interface_selection",
        "data-choice-url": "interface_selection_choice",
        "data-clear-url": "interface_selection_clear",
        "data-option-url": "interface_selection_option",
    },
    row_route="interface_row",
    auto_select=lambda request: interface_sync_options_menu(request)["auto_select_lag_members"],
)


def interface_choices(entries):
    """Return the member and VLAN choices of the draft *entries*, as the planner reads them."""
    return InterfaceChoices(
        members={
            int(key): int(entry.choices[MEMBER_CHOICE])
            for key, entry in entries.items()
            if MEMBER_CHOICE in entry.choices
        },
        vlans={
            int(key): {int(vid): choice for vid, choice in entry.choices[VLANS_CHOICE].items()}
            for key, entry in entries.items()
            if VLANS_CHOICE in entry.choices
        },
    )


def row_requirements(assessment, plans):
    """Return the :class:`RowRequirements` of the rows of an assessment, from their *plans*."""
    return RowRequirements(
        requirement_edges(assessment["port_stack_relationships"]),
        # Every row that the write check refuses, or that has no owner that the user may pick.
        blocked=frozenset(str(plan.port_id) for plan in plans.values() if plan.is_blocked),
    )


def row_labels(rows, row_keys):
    """Return the name that a text gives each row of *row_keys*, sorted; *rows* are the computed rows of the tab."""
    labels = {row["row_key"]: row["plan"].label for row in rows["table_rows"]}
    return sorted(labels.get(key) or INTERFACE_DRAFT.row_label(key) for key in row_keys)


def _choices_key(choices):
    """Return the part of the rows cache key that stands for *choices*."""
    return sorted(choices.members.items()), sorted((port, sorted(vids.items())) for port, vids in choices.vlans.items())


def assess_stored_snapshot(snapshot, interface_name_field):
    """Return the :func:`assess_interfaces` result of a stored snapshot, or None without one."""
    return assess_interfaces(snapshot, interface_name_field) if snapshot is not None else None


def read_interface_assessment(obj, server_key, interface_name_field, *, user):
    """
    Return the stored interfaces snapshot of *obj*, assessed for *interface_name_field*.

    *user* must be able to view the snapshot's source owner, as on the tab; *None* reads it without that check.

    Every interface reader (the tab, the verify, the sync and the relationship actions) reads through
    this function or :func:`assess_stored_snapshot`, so they all show and act on one derivation.

    Returns:
        dict | None: The :func:`assess_interfaces` result, or None when no snapshot can be read.

    """
    return assess_stored_snapshot(
        source_cache.read(obj, Resource.INTERFACES, server_key, user=user), interface_name_field
    )


def interface_state(view, subject, *, members, visible, ports, server_key, compared=False):
    """
    Return the NetBox state that the plan of the rows of *subject* reads, for the user of the request of *view*.

    Args:
        view (VlanAssignmentMixin): The view, bound to its request.
        subject (Device | VirtualMachine): The page object.
        members (Iterable): Every owner of the subject, also one that the user may not view.
        visible (Iterable): The owners that the user may view.
        ports (list[dict]): The rows of the snapshot.
        server_key (str): The LibreNMS server of the snapshot.
        compared (bool): Whether the caller compares every row with its interface.

    Returns:
        InterfaceState: The state.

    """
    visible = list(visible)
    return load_interface_state(
        subject,
        members=members,
        visible_ids=[owner.pk for owner in visible],
        user=view.request.user,
        server_key=server_key,
        ports=ports,
        rules=interface_rules_for_request(view.request),
        vlan_scopes=view.interface_vlan_scopes(visible, view.request.user),
        compared=compared,
    )


def project_rows(ports, assessment, state, plans, *, name_field, can_write):
    """
    Set what the table reads of each of the *ports*: its plan, and the links that its buttons write.

    Args:
        ports (Iterable[dict]): The rows of the assessment to project, changed in place.
        assessment (dict): The :func:`assess_interfaces` result.
        state (InterfaceState): The state of the plans.
        plans (dict[int, InterfaceRowPlan]): The plan of each row.
        name_field (str): The port field that names an interface.
        can_write (bool): Whether the user may write through the plugin.

    """
    context = relationship_context(state, can_write=can_write)
    maps = build_relationship_maps(assessment)
    unique_port_ids, unambiguous_name_port_ids = get_interface_port_identity_sets(assessment["ports"], name_field)
    for port in ports:
        plan = plans[normalize_librenms_port_id(port["port_id"])]
        project_row(port, plan, state.subject)
        port["enabled"] = interface_enabled_from_port(port)
        if port.get("ifAlias") in (port.get("ifDescr"), port.get("ifName")):
            port["ifAlias"] = ""
        resolve_relationship_row(
            context,
            port,
            plan.owner or state.subject,
            name_field,
            unique_port_ids,
            unambiguous_name_port_ids,
            maps,
        )


class BaseInterfaceTableView(
    VlanAssignmentMixin, LibreNMSAPIMixin, LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, CacheMixin, View
):
    """
    Base view for fetching interface data from LibreNMS and generating table data.

    Includes VLAN enrichment for interface VLAN sync functionality.
    """

    model = None  # To be defined in subclasses
    partial_template_name = "netbox_librenms_plugin/_interface_sync_content.html"
    interface_name_field = None

    def get_object(self, pk):
        """Retrieve the object (Device or VirtualMachine) the user may view."""
        # The plugin gate is model-level only, so scope the lookup or any pk is reachable.
        return self.page_object_or_404(self.model, pk=pk)

    def get_interfaces(self, obj):
        """
        Get interfaces related to the object.

        Should be implemented in subclasses.

        Args:
            obj (Device | VirtualMachine): Object whose interfaces to retrieve.

        Raises:
            NotImplementedError: Always, because subclasses must implement this method.

        """
        raise NotImplementedError

    def _failure_response(self, request, obj, interface_name_field, server_key, coordinator):
        """
        Record a failed refresh and render the tab, which has no snapshot now.

        The refresh URL accepts only POST, so a redirect to it would answer 405.

        Args:
            request (HttpRequest): Current request.
            obj (Device | VirtualMachine): Object of the sync page.
            interface_name_field (str): Name field of the LibreNMS ports.
            server_key (str): POST-scoped server key; the tab stays on this server.
            coordinator (SyncCacheConsistency): The state coordinator bound to the refresh plan.

        Returns:
            HttpResponse: The rendered partial.

        """
        coordinator.mark_refresh_failure(
            SyncTab.INTERFACES,
            server_key,
            actor_id=request_actor_id(request),
        )
        return self.render_sync_partial(
            request,
            obj,
            server_key,
            {
                "interface_sync": {"object": obj, "table": None, "cache_expiry": None, "server_key": server_key},
                "interface_name_field": interface_name_field,
            },
        )

    def get_select_related_field(self, obj):
        """Determine the appropriate select_related field based on object type."""
        if self.model.__name__.lower() == "virtualmachine":
            return "virtual_machine"
        return "device"

    def get_table(self, data, obj, interface_name_field):
        """
        Return the table class to use for rendering interface data.

        Can be overridden by subclasses to use different tables.

        Args:
            data: List of port data dicts
            obj: Device or VirtualMachine object
            interface_name_field: Field to use for interface name ('ifName' or 'ifDescr')

        """
        raise NotImplementedError("Subclasses must implement get_table()")

    def post(self, request, pk):
        """Refresh the interfaces snapshot from LibreNMS and render the tab."""
        obj = self.get_object(pk)

        interface_name_field = get_interface_name_field(request, obj)

        # Rebind the API to the POSTed server, so discovery and acquisition use the server of the tab.
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            # This POST is HTMX (the success path swaps in the partial), so a bare redirect would
            # swap a full page into the partial target AND drop the migrated-donor context —
            # re-enabling sync controls on a migrated donor. Render the partial with migrated
            # context resolved under the active session key (the POSTed key is now known-invalid),
            # mirroring the ip/cables/modules/vlan stale-key error paths.
            # rebind_api_for_server() returned None precisely to avoid constructing a missing/
            # misconfigured default client, so don't touch the lazy `librenms_api` property here —
            # it could raise and turn this HTMX error path back into a 500. Read the already-cached
            # client's key (else "default").
            active_server_key = self.active_server_key
            return self.render_sync_partial(
                request,
                obj,
                active_server_key,
                {
                    "interface_sync": {"object": obj, "table": None, "cache_expiry": None, "server_key": None},
                    "interface_name_field": interface_name_field,
                },
            )

        # Every Virtual Chassis member shares the planned snapshot owner.
        plan = source_cache.authorized_plan(request, obj, server_key=server_key, resources=[Resource.INTERFACES])
        coordinator = SyncCacheConsistency.for_refresh(plan, request)
        sync_device = plan.owner(Resource.INTERFACES)
        if self.stored_librenms_id(sync_device, server_key) is None:
            # A failed refresh must not leave an older snapshot to act on.
            source_cache.delete_planned(plan)
            messages.error(request, self.not_linked_message(server_key))
            return self._failure_response(request, obj, interface_name_field, server_key, coordinator)

        result = source_cache.refresh(request, plan)
        if result.error is not None:
            messages.error(request, f"Failed to fetch interfaces from LibreNMS: {result.error}")
            return self._failure_response(request, obj, interface_name_field, server_key, coordinator)

        # The host rows stay usable when only the OOB controller's ports are missing.
        oob_blocked = "oob" in result.blocked
        if oob_blocked:
            notice = source_cache.blocker_notice(result.blocked["oob"])
            logger.warning("Interfaces of %s refreshed without OOB rows: %s", sync_device, notice)
        snapshot_cached = coordinator.mark_refresh_outcome(
            SyncTab.INTERFACES,
            server_key,
            actor_id=request_actor_id(request),
        )
        try:
            context = self.get_context_data(request, obj, interface_name_field, server_key, snapshot=result.snapshot)
        except source_cache.SnapshotUnavailable:
            messages.error(request, "Interface data could not be cached. Refresh again before syncing.")
            return self._failure_response(request, obj, interface_name_field, server_key, coordinator)
        except source_cache.SourceChanged:
            messages.error(request, source_cache.IDENTITY_CHANGED)
            return self._failure_response(request, obj, interface_name_field, server_key, coordinator)
        if snapshot_cached:
            scope = "Host interface" if oob_blocked else "Interface"
            messages.success(request, f"{scope} data refreshed successfully.")
        else:
            messages.error(
                request,
                "Interface data could not be cached, so the tab has no snapshot to show. "
                "Refresh again; see server logs for details.",
            )

        return self.render_sync_partial(
            request,
            obj,
            server_key,
            {
                "interface_sync": context,
                "interface_name_field": interface_name_field,
            },
        )

    def _interface_rows(
        self,
        request,
        obj,
        interface_name_field,
        server_key,
        snapshot,
        choices,
    ):
        """
        Return the rows of the whole snapshot with *choices*, and the device-wide state around them.

        The computed rows are reused while the snapshot, the choices, the viewer and the NetBox rows that they
        read are unchanged.
        """
        chassis = self.sync_view_scope(obj).chassis

        def compute():
            return self._compute_interface_rows(
                request,
                obj,
                interface_name_field,
                server_key,
                assess_stored_snapshot(snapshot, interface_name_field),
                chassis,
                choices,
            )

        if snapshot is None:
            return compute()
        owner_ids = [owner.pk for owner in chassis.attribution_members]
        owner_field = self.get_select_related_field(obj)
        interfaces = self.get_interfaces(obj).model.objects.filter(**{f"{owner_field}_id__in": owner_ids})
        owners = type(obj).objects.filter(pk__in=owner_ids)
        holders = port_holders(snapshot_port_ids(snapshot), server=server_key)
        own_interfaces = {(interfaces.model._meta.label_lower, pk) for pk in interfaces.values_list("pk", flat=True)}
        key = rows_key(
            # A row with no resolved member belongs to the viewed member, so each member page has its own rows.
            obj.pk,
            server_key,
            snapshot.snapshot_id,
            request.user.pk,
            permission_fingerprint(request.user),
            permission_scope(request.user, owners, interfaces),
            interface_name_field,
            _choices_key(choices),
            netbox_fingerprint(owners, interfaces),
            # An interface of another owner can hold a port of the snapshot, and the user may view it or not.
            sorted(holders.items()),
            sorted(shown_foreign_ports(holders, own_interfaces, request.user, server_key)),
        )
        return cached_rows(key, compute)

    def _compute_interface_rows(
        self,
        request,
        obj,
        interface_name_field,
        server_key,
        assessment,
        chassis,
        choices,
    ):
        """
        Compute the rows of the interface table and the device-wide state around them.

        This reads every NetBox interface of the device (and of each Virtual Chassis member) and plans
        every row of the LibreNMS snapshot against it, so it is the expensive part of a render. Rows are
        attributed to every member of *chassis*; a row owned by a member the actor may not view carries
        ``member_withheld`` and no member pk.

        Returns:
            dict: The VLAN scope, the rows, ignored ones too (None without a snapshot), the counts, the NetBox-only list
                and the snapshot state the tab reports.

        """
        state = interface_state(
            self,
            obj,
            members=chassis.attribution_members,
            visible=chassis.visible,
            ports=assessment["ports"] if assessment is not None else [],
            server_key=server_key,
            compared=True,
        )
        scopes = state.vlan_scopes.values()
        rows = {
            "vlan_groups": list({group.pk: group for scope in scopes for group in scope.groups}.values()),
            "hidden_ipam_permissions": list(
                dict.fromkeys(name for scope in scopes for name in scope.hidden_permissions)
            ),
            "vlan_scope_incomplete": any(scope.incomplete for scope in scopes),
            "table_rows": None,
            "ignored_count": 0,
            "requirements": None,
            "netbox_only_interfaces": [],
            "migrated": False,
            "oob_incomplete": False,
            "oob_blockers": (),
            "relationship_diagnostics": None,
        }
        if assessment is None:
            return rows

        ports = assessment["ports"]
        plans = plan_interface_rows(assessment, choices, state, name_field=interface_name_field)
        project_rows(
            ports, assessment, state, plans, name_field=interface_name_field, can_write=self.has_write_permission()
        )
        # Each row keeps its sync state (``_sync_state``), so the rows cache holds it and a filter reads it.
        for port in ports:
            row_sync_state(port, server_key=server_key)
            # No control of a row that shares its port ID says which row it acts on.
            port["row_key"] = None if port["plan"].port_id_shared else str(port["plan"].port_id)
            port["operation"] = port["plan"].offered
        return rows | {
            "table_rows": ports,
            "ignored_count": sum(port["plan"].is_ignored for port in ports),
            "requirements": row_requirements(assessment, plans),
            "netbox_only_interfaces": self._netbox_only_interfaces(obj, state, plans),
            # A migrated donor hides the bulk form, so its rows must not carry a relationship button either.
            "migrated": bool(build_migrated_context(obj, server_key).get("migrated_to_marker")),
            "oob_incomplete": assessment["oob_incomplete"],
            "oob_blockers": assessment["oob_blockers"],
            # What the device's port_stack held and what each rule made of it.
            "relationship_diagnostics": relationship_diagnostics_report(assessment, interface_name_field),
        }

    @staticmethod
    def _netbox_only_interfaces(obj, state, plans):
        """Return the viewable interfaces that no row stands for, and whose name no host row takes."""
        matched = {plan.interface.pk for plan in plans.values() if plan.interface is not None}
        claimed = {
            ((plan.owner or obj).pk, plan.synced_name)
            for plan in plans.values()
            if not plan.is_oob and plan.synced_name is not None
        }
        names = {member.pk: member.name for member in state.members}
        interfaces = []
        for interface in state.interfaces:
            owner_id = getattr(interface, state.owner_field)
            if (
                interface.pk not in state.viewable_ids
                or interface.pk in matched
                or (owner_id, interface.name) in claimed
            ):
                continue
            interfaces.append(
                {
                    "id": interface.pk,
                    "name": interface.name,
                    "device_name": names[owner_id],
                    "device_id": owner_id,
                    "type": str(getattr(interface, "type", "Virtual") or "Unknown"),
                    "enabled": interface.enabled,
                    "description": interface.description or "",
                    "url": interface.get_absolute_url(),
                }
            )
        return interfaces

    def get_context_data(self, request, obj, interface_name_field, server_key=None, *, snapshot=None):
        """
        Build the context data for the interface sync view, from the stored interfaces snapshot.

        Args:
            request: The current HTTP request.
            obj: The NetBox device (or VC member) being synced.
            interface_name_field: The interface name field preference; resolved from
                the request when None.
            server_key: The LibreNMS server key; resolved from the API client when
                None.
            snapshot: The acquired source receipt. None reads the bound cache on navigation.

        Returns:
            dict: The template context (object, table, vlan_groups, server_key,
                oob_incomplete and related render state).

        """
        table = None
        filtered_from = None
        if interface_name_field is None:
            interface_name_field = get_interface_name_field(request, obj)
        # The filters show their errors also when no snapshot is cached.
        filters = parse_table_filters(request.GET, lambda rows: self.get_table(rows, obj, interface_name_field))

        unresolved = False
        if server_key is None:
            # GET render (no POST-resolved key threaded in): rebind + scope the snapshot read
            # to ?server_key (shared helper) so a non-default-server tab reads that server's
            # snapshot, not the default's. An unresolved non-blank key scopes to that key (miss).
            server_key, unresolved = self.resolve_get_render_server_key(request)

        # An unresolved key left self.librenms_api on the default server, so render an empty tab for the requested key.
        if snapshot is not None:
            source_cache.require_cached(obj, Resource.INTERFACES, server_key, snapshot, user=request.user)
        elif not unresolved and server_key is not None:
            snapshot = source_cache.read(obj, Resource.INTERFACES, server_key, user=request.user)

        draft = INTERFACE_DRAFT.open(request, obj, server_key, snapshot) if snapshot is not None else None
        entries = draft.entries() if draft is not None else {}
        rows = self._interface_rows(
            request, obj, interface_name_field, server_key, snapshot, interface_choices(entries)
        )
        vlan_groups = rows["vlan_groups"]
        hidden_ipam_permissions = rows["hidden_ipam_permissions"]
        vlan_scope_incomplete = rows["vlan_scope_incomplete"]
        ignored_count = rows["ignored_count"]
        netbox_only_interfaces = rows["netbox_only_interfaces"]
        show_ignored = show_ignored_interfaces(request)
        draft_state = {}
        if draft is not None:
            # The filter runs after every whole-snapshot step above, so the counts and the ignored split
            # describe the whole device. Every hop of the tab carries the page query, so the toggle is read from it.
            listed = [row for row in rows["table_rows"] if show_ignored or not row["plan"].is_ignored]
            table, filters, filtered_from = filter_sync_table(
                request, listed, partial(self._draft_table, request, obj, interface_name_field, rows)
            )
            table.configure(request)
            shown = [bound.record for bound in table.page.object_list] if filters.is_valid else []
            self._show_rows(request, obj, server_key, shown, rows, draft)
            INTERFACE_DRAFT.bind(table, request, obj, server_key, draft, filters)
            offered = INTERFACE_DRAFT.offered(rows["table_rows"])
            refused = INTERFACE_DRAFT.refused_rows(request, obj, server_key, entries, offered)
            draft_state = draft_context(table, draft) | {
                "hidden_refused": row_labels(rows, refused.keys() - {row["row_key"] for row in shown})
            }

        cache_ttl = (
            source_cache.remaining_ttl(obj, Resource.INTERFACES, server_key, snapshot=snapshot)
            if snapshot is not None
            else None
        )
        cache_expiry = timezone.now() + timezone.timedelta(seconds=cache_ttl) if cache_ttl else None

        return {
            "object": obj,
            "table": table,
            "vlan_groups": vlan_groups,
            "last_fetched": snapshot.finished_at if snapshot is not None else None,
            "cache_expiry": cache_expiry,
            "interface_name_field": interface_name_field,
            "netbox_only_interfaces": netbox_only_interfaces,
            "server_key": server_key,
            "oob_incomplete": rows["oob_incomplete"],
            "oob_blockers": rows["oob_blockers"],
            "relationship_diagnostics": rows["relationship_diagnostics"],
            "hidden_ipam_permissions": hidden_ipam_permissions,
            "vlan_scope_incomplete": vlan_scope_incomplete,
            "show_ignored": show_ignored,
            "ignored_count": ignored_count,
            "filters": filters,
            # The row count before the filter, shown only while a filter narrows the table.
            "filtered_from": filtered_from,
            "sync_options": interface_sync_options_menu(request)
            | ({"auto_select_lag_members": draft.auto_select} if draft is not None else {}),
            **draft_state,
        }

    def _draft_table(self, request, obj, interface_name_field, rows, records):
        """Return the table of the row *records* of the computed *rows*."""
        table = self.get_table(records, obj, interface_name_field)
        table.migrated_to_marker = rows["migrated"]
        # A filter reads the cell texts, and some follow the columns that the user excludes.
        table.bind_request(request)
        return table

    @staticmethod
    def _show_rows(request, obj, server_key, records, rows, draft):
        """Add to each shown row what the *draft* says of it, its token, and the rows that a check of it takes along."""
        INTERFACE_DRAFT.show_selection(request, obj, server_key, records, draft.entries())
        context = confirmation_intent.context_for(request.user, obj, server_key)
        for row in records:
            key = row["row_key"]
            row["evidence_token"] = row["plan"].evidence(context)
            row["requires"] = sorted(rows["requirements"].required_by({key})) if key is not None else []

    def draft_rows(self, request, obj, server_key, snapshot, entries):
        """Return the computed rows of *snapshot* with the choices of the draft *entries*, as the tab shows them."""
        return self._interface_rows(
            request, obj, get_interface_name_field(request, obj), server_key, snapshot, interface_choices(entries)
        )

    def row_html(self, request, obj, server_key, snapshot, draft, row_key):
        """Return the ``<tr>`` of one row as the tab's table renders it, or None when no current row has *row_key*."""
        rows = self.draft_rows(request, obj, server_key, snapshot, draft.entries())
        row = next((row for row in rows["table_rows"] if row["row_key"] == row_key), None)
        if row is None:
            return None
        self._show_rows(request, obj, server_key, [row], rows, draft)
        table = self._draft_table(request, obj, get_interface_name_field(request, obj), rows, [row])
        table.configure(request)
        return render_to_string(ROWS_TEMPLATE, {"rows": table.rows}, request=request)
