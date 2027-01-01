import json
import logging

from django.contrib import messages
from django.core.cache import cache
from django.utils import timezone
from django.views import View

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.interfaces import (
    InterfaceChoices,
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
from netbox_librenms_plugin.server_mappings import port_holders
from netbox_librenms_plugin.sync_cache import SyncCacheConsistency, SyncTab, request_actor_id
from netbox_librenms_plugin.sync_filters import filter_sync_table, parse_table_filters, show_ignored_interfaces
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
        cache_device,
        snapshot,
        chassis,
        *,
        show_ignored,
    ):
        """Return the computed rows, reused while the snapshot, the viewer and the NetBox rows they read are unchanged."""

        def compute():
            return self._compute_interface_rows(
                request,
                obj,
                interface_name_field,
                server_key,
                cache_device,
                assess_stored_snapshot(snapshot, interface_name_field),
                chassis,
                show_ignored=show_ignored,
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
            cache_device.pk,
            # A row with no resolved member belongs to the viewed member, so each member page has its own rows.
            obj.pk,
            server_key,
            snapshot.snapshot_id,
            request.user.pk,
            permission_fingerprint(request.user),
            permission_scope(request.user, owners, interfaces),
            interface_name_field,
            show_ignored,
            cache.get(self.get_vlan_overrides_key(cache_device, server_key)),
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
        cache_device,
        assessment,
        chassis,
        *,
        show_ignored,
    ):
        """
        Compute the rows of the interface table and the device-wide state around them.

        This reads every NetBox interface of the device (and of each Virtual Chassis member) and plans
        every row of the LibreNMS snapshot against it, so it is the expensive part of a render. Rows are
        attributed to every member of *chassis*; a row owned by a member the actor may not view carries
        ``member_withheld`` and no member pk.

        Returns:
            dict: The VLAN scope, the table rows (None without a snapshot), the counts, the NetBox-only list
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
            "blocked_port_ids": [],
            "netbox_only_interfaces": [],
            "migrated": False,
            "oob_incomplete": False,
            "oob_blockers": (),
            "relationship_diagnostics": None,
        }
        if assessment is None:
            return rows

        ports = assessment["ports"]
        # The "apply to all" choices, under the key of the sync device: a member page reads the same ones.
        choices = InterfaceChoices(vlans_for_all=cache.get(self.get_vlan_overrides_key(cache_device, server_key)) or {})
        plans = plan_interface_rows(assessment, choices, state, name_field=interface_name_field)
        project_rows(
            ports, assessment, state, plans, name_field=interface_name_field, can_write=self.has_write_permission()
        )
        # Every port fed the matching and naming. Only now are ignored rows left out, and before
        # pagination, so the page counts only the rows it shows.
        shown = ports if show_ignored else [port for port in ports if not port["plan"].is_ignored]
        # Each row keeps its sync state (``_sync_state``), so the rows cache holds it and a filter reads it.
        for port in shown:
            row_sync_state(port, server_key=server_key)
        return rows | {
            "table_rows": shown,
            "ignored_count": sum(port["plan"].is_ignored for port in ports),
            # Every row the write check refuses, or that has no owner the user may pick: the browser walk skips them.
            "blocked_port_ids": [port["port_id"] for port in ports if port["plan"].is_blocked],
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
        # Every hop of the tab carries the page query, so the toggle is read from it only.
        show_ignored = show_ignored_interfaces(request)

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
            cache_device = source_cache.require_cached(
                obj, Resource.INTERFACES, server_key, snapshot, user=request.user
            )
        else:
            snapshot = (
                None
                if unresolved or server_key is None
                else source_cache.read(obj, Resource.INTERFACES, server_key, user=request.user)
            )
            cache_device = (
                source_cache.receipt_owner(obj, Resource.INTERFACES, server_key, snapshot, user=request.user)
                if snapshot is not None
                else None
            )
            if cache_device is None:
                snapshot = None
                cache_device = obj

        chassis = self.sync_view_scope(obj).chassis

        rows = self._interface_rows(
            request,
            obj,
            interface_name_field,
            server_key,
            cache_device,
            snapshot,
            chassis,
            show_ignored=show_ignored,
        )
        vlan_groups = rows["vlan_groups"]
        hidden_ipam_permissions = rows["hidden_ipam_permissions"]
        vlan_scope_incomplete = rows["vlan_scope_incomplete"]
        ignored_count = rows["ignored_count"]
        blocked_port_ids = rows["blocked_port_ids"]
        netbox_only_interfaces = rows["netbox_only_interfaces"]
        if rows["table_rows"] is not None:
            table_rows, migrated = rows["table_rows"], rows["migrated"]

            def build_table(rows):
                built = self.get_table(rows, obj, interface_name_field)
                built.migrated_to_marker = migrated
                # A filter reads the cell texts, and some follow the columns that the user excludes.
                built.bind_request(request)
                return built

            # The filter runs after every whole-snapshot step above, so the counts, the ignored
            # split and the blocked IDs describe the whole device.
            table, filters, filtered_from = filter_sync_table(request, table_rows, build_table)
            table.configure(request)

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
            # The Bulk VC Member dialog offers only the members the user may view.
            "virtual_chassis_members": list(chassis.visible) if getattr(obj, "virtual_chassis", None) else [],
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
            "sync_options": interface_sync_options_menu(request),
            # The browser's related-row walk skips these, on this page and on every other.
            "blocked_port_ids_json": json.dumps([str(port_id) for port_id in blocked_port_ids if port_id is not None]),
        }
