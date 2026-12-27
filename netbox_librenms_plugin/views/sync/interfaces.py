import logging
from dataclasses import dataclass, field
from functools import partial

from dcim.models import Device, Interface, VirtualChassis
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views import View
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin.assessment.interfaces import (
    HIDDEN_INTERFACE,
    TARGET_UNAVAILABLE_REASON,
    InterfaceChoices,
    plan_interface_rows,
)
from netbox_librenms_plugin.assessment.vlans import choice_group
from netbox_librenms_plugin.constants import (
    NAME_OWNER_STALE,
    OOB_INVENTORY_SOURCE,
    REPORTED_NAME_PORT_COLLISION_REASON,
)
from netbox_librenms_plugin.interface_apply import (
    apply_interface_relationship,
    apply_rows,
    log_write,
    promote_lag_aggregate,
    promote_parent_child,
)
from netbox_librenms_plugin.interface_relationships import (
    build_interface_index,
    filter_interface_index,
    interface_owner_for_object,
    interface_queryset_for_object,
    lag_aggregate_needs_promotion,
    parent_child_needs_promotion,
    promotion_conflict,
    relationship_candidate_q,
    resolve_interface_by_port_id,
)
from netbox_librenms_plugin.interface_rules import (
    decision_reason,
    interface_rules_for_request,
)
from netbox_librenms_plugin.interface_sync import (
    collect_component_writes,
    interface_owner_platform_id,
)
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.server_mappings import (
    AmbiguousLibreNMSIdError,
    LibreNMSPortBindingConflict,
    assign_port,
    claim_librenms_port_binding,
    find_port_owner,
    persist_mapping,
    read_mapping,
)
from netbox_librenms_plugin.sync_cache import (
    SyncTab,
    apply_request_cache_transition,
    apply_transition_to_response,
    schedule_request_cache_mutation,
)
from netbox_librenms_plugin.sync_query import page_query_url
from netbox_librenms_plugin.sync_view_scope import Withheld, visible_to
from netbox_librenms_plugin.transactions import (
    CommittedFollowUpError,
    atomic_with_events,
    classify_conflict,
    run_transaction,
    saved_in_scope,
)
from netbox_librenms_plugin.utils import (
    build_migrated_context,
    get_interface_name_field,
    get_interface_port_identity_sets,
    normalize_relationship_maps,
    validation_error_detail,
)
from netbox_librenms_plugin.views.base.interfaces_view import interface_state, read_interface_assessment
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    VlanAssignmentMixin,
    relock_scoped_row,
)

logger = logging.getLogger(__name__)


class _DuplicatedSelectionError(Exception):
    """The related-row walk reached a port ID the cached snapshot holds more than once."""


@dataclass
class _RowSelection:
    """
    The existing interfaces that one sync attempt may change or name, read before its first write.

    Every pass of the attempt reads the change scope here, never again from the database: a write
    of the attempt can take a row out of the scope for a moment, and the final check decides on the
    rows as the attempt leaves them. A row that the attempt creates may be changed, and a text names
    it by the name that the user selected. A retry is a new attempt, so it reads a new selection.
    """

    model: type
    changeable_ids: frozenset
    # The name of each row that the user may see (view or change), read with the scope.
    viewable_names: dict
    created_names: dict = field(default_factory=dict)

    @classmethod
    def of_state(cls, state):
        """Return the selection of the attempt that loaded the interface *state*."""
        names = {interface.pk: interface.name for interface in state.interfaces if interface.pk in state.viewable_ids}
        return cls(state.model, state.changeable_ids, names)

    def selected(self, model, pk):
        """Return whether the attempt may write row *pk* of *model*: a selected row, or one that it created."""
        return model is self.model and (pk in self.changeable_ids or pk in self.created_names)

    def may_change(self, interface):
        """Return whether the attempt may write *interface*."""
        return self.selected(type(interface), interface.pk)

    def add_created(self, pk, name):
        """Record the interface *pk*, which the attempt created with the *name* that the user selected."""
        self.created_names[pk] = name

    def shown_name(self, model, pk):
        """Return the name that a text may show for row *pk* of *model*, or None when the user may not view it."""
        if model is not self.model:
            return None
        return self.created_names.get(pk, self.viewable_names.get(pk))

    def shown(self, interface):
        """Return the name of *interface* for a text, or ``HIDDEN_INTERFACE`` when the user may not view it."""
        name = self.shown_name(type(interface), interface.pk)
        return HIDDEN_INTERFACE if name is None else name

    def check_writes(self, writes):
        """
        Refuse the attempt when a row of *writes* is outside the user's scope or outside this selection.

        This is the final write check. Call it after the last write, inside the transaction of the writes.

        Raises:
            _RowsOutsideScopeError: A written row is outside the scope. The text names only a row that the user may see.

        """
        if refused := writes.outside_scope(self.selected):
            named = sorted(
                (name, actions) for model, pk, actions in refused if (name := self.shown_name(model, pk)) is not None
            )
            raise _RowsOutsideScopeError(named, len(refused) - len(named))


class _RowsOutsideScopeError(Exception):
    """Rows that a sync attempt wrote are outside the user's add or change scope; the attempt rolls back."""

    def __init__(self, named, hidden):
        rows = ", ".join(f"{name} ({', '.join(actions)})" for name, actions in named)
        if hidden:
            # Nothing identifies a row that the user may not view: not its name, not its actions.
            unnamed = f"{hidden} interface{'s' if hidden > 1 else ''} you cannot view"
            rows = f"{rows} and {unnamed}" if rows else unnamed
        self.user_message = (
            f"Nothing was saved. These interfaces are outside the scope of your permissions after the sync: {rows}."
        )
        super().__init__(self.user_message)


_DUPLICATED_SELECTION_MESSAGE = (
    "Selected LibreNMS port IDs are duplicated in the cached interface data. "
    "Refresh LibreNMS data and resolve the duplicate IDs before syncing."
)


def _duplicated_port_ids(ports_data):
    """Return the port IDs the snapshot holds more than once, or on both the host and the OOB side."""
    host_port_id_counts = {}
    port_id_sources = {}
    for port in ports_data:
        port_id = normalize_librenms_port_id(port.get("port_id"))
        if port_id is not None:
            is_oob = port.get("_source") == OOB_INVENTORY_SOURCE
            port_id_sources.setdefault(port_id, set()).add(is_oob)
            if not is_oob:
                host_port_id_counts[port_id] = host_port_id_counts.get(port_id, 0) + 1
    return {
        port_id
        for port_id, sources in port_id_sources.items()
        if host_port_id_counts.get(port_id, 0) > 1 or len(sources) > 1
    }


def _skipped_text(name, reason):
    """Return how the skipped-rows message names one row that a sync did not write, or one link."""
    return f"{name or '(unnamed)'} ({reason})"


@dataclass(frozen=True)
class _InterfaceSyncOutcome:
    """What one committed sync attempt reports; ``post()`` publishes it after the transaction."""

    skipped_conflicts: tuple
    kept_name_conflicts: tuple
    synced_count: int
    mutated: bool
    warnings: tuple


class SyncInterfacesView(
    LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, VlanAssignmentMixin, CacheMixin, View
):
    """Sync selected interfaces from LibreNMS into NetBox."""

    def get_required_permissions_for_object_type(self, object_type):
        """Return the required permissions based on object type."""
        # The owner is resolved through a restricted queryset (get_object), so its view
        # permission is stated here: a missing grant is an explicit 403, not a 404.
        if object_type == "device":
            return [("view", Device), ("add", Interface), ("change", Interface)]
        elif object_type == "virtualmachine":
            return [("view", VirtualMachine), ("add", VMInterface), ("change", VMInterface)]
        else:
            raise Http404(f"Invalid object type: {object_type}")

    def post(self, request, object_type, object_id):
        """Sync selected interfaces from LibreNMS into NetBox."""
        # Set permissions dynamically based on object type
        self.required_object_permissions = {
            "POST": self.get_required_permissions_for_object_type(object_type),
        }

        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions("POST"):
            return error

        obj = self.get_object(object_type, object_id)
        self.object = obj  # Store for use in sync methods

        interface_name_field = get_interface_name_field(request, obj)

        # Rebind the client to the POSTed server so cache reads, per-server id writes and
        # the redirect all use the exact server the user was viewing. Fail closed on a
        # stale/unknown key — the old `or self.librenms_api.server_key` fallback rebuilt
        # the lazy client, which can resolve to a different server (wrong-server sync) or
        # raise on a misconfigured default (500).
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self._tab_response(request, object_type, interface_name_field, None)
        submitted = self.get_selected_port_ids(request)
        if submitted is None:
            return self._tab_response(request, object_type, interface_name_field, server_key)

        assessment = self.read_assessment(request, obj, server_key)
        if assessment is None:
            return self._tab_response(request, object_type, interface_name_field, server_key)
        if submitted & _duplicated_port_ids(assessment["ports"]):
            messages.warning(request, _DUPLICATED_SELECTION_MESSAGE)
            return self._tab_response(request, object_type, interface_name_field, server_key)
        try:
            choices = self._row_choices(submitted, assessment["ports"])
        except ValueError:
            messages.error(
                request, "The request names a VLAN scope that does not exist. Refresh the page and try again."
            )
            return self._tab_response(request, object_type, interface_name_field, server_key)

        try:
            outcome = run_transaction(
                lambda: self._sync_attempt(
                    submitted,
                    choices,
                    assessment,
                    request.POST.getlist("exclude_columns"),
                    interface_name_field,
                    server_key,
                )
            )
        except LibreNMSPortBindingConflict as conflict:
            messages.warning(request, str(conflict))
            return self._tab_response(request, object_type, interface_name_field, server_key)
        except _DuplicatedSelectionError:
            # The walk reached a duplicated port before anything was written; the attempt rolled back.
            messages.warning(request, _DUPLICATED_SELECTION_MESSAGE)
            return self._tab_response(request, object_type, interface_name_field, server_key)
        except _RowsOutsideScopeError as refused:
            messages.error(request, refused.user_message)
            return self._tab_response(request, object_type, interface_name_field, server_key)
        except IntegrityError:
            # The runner checks Django's deferred foreign keys as the attempt's last step. A related
            # row deleted mid-sync therefore surfaces here, past every inner savepoint handler.
            logger.warning("Bulk sync: rolled back by a concurrent DB conflict", exc_info=True)
            messages.error(
                request,
                "The sync was rolled back by a concurrent change to a related interface. "
                "Refresh the LibreNMS data and try again.",
            )
            return self._tab_response(request, object_type, interface_name_field, server_key)

        self._publish(outcome)
        if outcome.mutated:
            cache_transition = schedule_request_cache_mutation(
                request,
                obj,
                SyncTab.INTERFACES,
                server_key,
            )
        else:
            cache_transition = None
        return apply_transition_to_response(
            request, self._tab_response(request, object_type, interface_name_field, server_key), cache_transition
        )

    def _publish(self, outcome):
        """Add the messages of the committed *outcome*."""
        for warning in outcome.warnings:
            messages.warning(self.request, warning)
        if outcome.skipped_conflicts:
            skipped = ", ".join(outcome.skipped_conflicts)
            messages.warning(
                self.request,
                f"{len(outcome.skipped_conflicts)} interface(s) skipped: {skipped}.",
            )
        for current_name, reported_name, conflict_reason in outcome.kept_name_conflicts:
            reason = (
                f"the {conflict_reason}"
                if conflict_reason is not None
                else "the reported name is in use on the same interface owner"
            )
            subject = HIDDEN_INTERFACE.capitalize() if current_name is None else f"Interface '{current_name}'"
            messages.warning(self.request, f"{subject} kept its current name because {reason}: '{reported_name}'.")
        # Only claim success when at least one interface was actually synced. Track an explicit
        # synced count rather than comparing skip-vs-selected sizes: a single selected display name
        # can be skipped after another selected port succeeds, so the explicit count remains the
        # source of truth for the success banner.
        if outcome.synced_count > 0:
            messages.success(self.request, "Selected interfaces synced successfully.")

    def _row_choices(self, submitted, ports):
        """
        Return the member and the VLAN scopes that the form posts for the *submitted* rows.

        Every other row keeps its inferred member and the automatic VLAN rule.

        Raises:
            ValueError: A posted value names no VLAN scope.

        """
        posted = self.request.POST
        members, vlans = {}, {}
        for port in ports:
            port_id = normalize_librenms_port_id(port.get("port_id"))
            if port_id not in submitted:
                continue
            members[port_id] = tuple(posted.getlist(f"device_selection_{port_id}"))
            vlans[port_id] = {}
            for vid in filter(None, (port["untagged_vlan"], *port["tagged_vlans"])):
                choice = posted.get(f"vlan_group_{port_id}_{vid}")
                if choice is not None:
                    choice_group(choice)
                    vlans[port_id][vid] = choice
        return InterfaceChoices(members=members, vlans=vlans)

    def _sync_attempt(self, submitted, choices, assessment, excluded, interface_name_field, server_key):
        """
        Run one attempt of the sync transaction and return what it reports.

        ``run_transaction`` calls this once for each attempt. Each attempt locks the owners, claims the
        ports, reads NetBox and plans the rows again, so a retry reads nothing that a failed attempt
        derived. It adds no message: ``post()`` publishes the committed outcome.

        Three rules decide the scope, each in one place. Selection: the state that the attempt loads
        before its first write says which rows it may change and which a text may name. Write: after the
        last write, each interface row that the attempt created or changed must be in the user's change
        scope, and each created row also in the add scope (``_RowSelection.check_writes``); one row
        outside the scope rolls the whole attempt back, as a NetBox edit view does, and the runner does
        not retry it. Display: every text names a row through that state.

        Args:
            submitted (set[int]): The port IDs the user selected.
            choices (InterfaceChoices): The members and VLAN scopes that the form posts.
            assessment (dict): The assessed snapshot.
            excluded (list[str]): The columns this sync must not write.
            interface_name_field (str): Port field that contains the interface name.
            server_key (str): The validated POSTed server key.

        Returns:
            _InterfaceSyncOutcome: What the attempt synced, skipped and warned about.

        Raises:
            _RowsOutsideScopeError: A written row is outside the user's add or change scope.
            _DuplicatedSelectionError: The related-row walk reached a port that the snapshot holds twice.

        """
        relations = (
            normalize_relationship_maps(assessment["port_stack_relationships"])
            if self.request.POST.get("auto_select_lag_members")
            else ()
        )
        with collect_component_writes(self.request.user) as writes:
            owners = self._lock_owners(self.object)
            if not owners:
                return self._unavailable_outcome(submitted, assessment["ports"], interface_name_field)
            self._claim_ports(submitted, relations, assessment["ports"], server_key)
            state, plans = self._plan_rows(owners, choices, assessment, interface_name_field, server_key)
            taken, skipped = self._expand_related_rows(submitted, relations, assessment["ports"], plans)
            # The form has no VLAN choice for a row that the walk adds, so its VLANs stay.
            rows = {
                port_id: plan.without_vlans() if port_id in taken else plan
                for port_id, plan in plans.items()
                if port_id in submitted | taken
            }
            refused = {port_id: reason for port_id, plan in rows.items() if (reason := plan.refusal_for(excluded))}
            applied = apply_rows(
                [plan for port_id, plan in rows.items() if port_id not in refused], state, excluded=excluded
            )
        selection = _RowSelection.of_state(state)
        for port_id in applied.created:
            selection.add_created(applied.written[port_id].pk, rows[port_id].effects.name.value)
        selection.check_writes(writes)
        refused |= applied.refused
        skipped += [_skipped_text(plan.label, refused[port_id]) for port_id, plan in rows.items() if port_id in refused]
        skipped += [
            _skipped_text(selection.shown(applied.written[port_id]), rows[port_id].link_refusal(relation, reason))
            for port_id, relation, reason in applied.refused_links
        ]
        vlan_warning = None if "vlans" in excluded else self._vlan_scope_warning(rows, submitted, state)
        return _InterfaceSyncOutcome(
            skipped_conflicts=tuple(skipped),
            kept_name_conflicts=tuple(
                (selection.shown_name(state.model, interface.pk), kept.reported, kept.reason)
                for port_id, interface in applied.written.items()
                if (kept := rows[port_id].kept_name) is not None and "name" not in excluded
            ),
            synced_count=len(applied.written),
            mutated=applied.changed,
            warnings=(vlan_warning,) if vlan_warning else (),
        )

    @staticmethod
    def _unavailable_outcome(submitted, ports, interface_name_field):
        """Return the outcome of an attempt that finds no owner to lock: it skips every submitted row."""
        return _InterfaceSyncOutcome(
            skipped_conflicts=tuple(
                _skipped_text(port.get(interface_name_field), TARGET_UNAVAILABLE_REASON)
                for port in ports
                if normalize_librenms_port_id(port.get("port_id")) in submitted
            ),
            kept_name_conflicts=(),
            synced_count=0,
            mutated=False,
            warnings=(),
        )

    @staticmethod
    def _related_port_ids(port_ids, relations):
        """Return the ports that one step of the related-row walk reaches from *port_ids*."""
        if not relations:
            return set()
        lag_members, sub_interfaces, bridge_members = relations
        related = {member_id for member_id, aggregate_id in lag_members.items() if aggregate_id in port_ids}
        related.update(parent_id for child_id, parent_id in sub_interfaces.items() if child_id in port_ids)
        related.update(bridge_id for member_id, bridge_id in bridge_members.items() if member_id in port_ids)
        return related

    def _claim_ports(self, submitted, relations, ports, server_key):
        """
        Claim every port that the attempt can write, before it reads NetBox.

        The plan decides which related rows the walk adds, so every port that the walk can reach is claimed.

        Raises:
            LibreNMSPortBindingBusy: Another open transaction holds one of the claims.

        """
        claimed, frontier = set(), set(submitted)
        while frontier:
            claimed |= frontier
            frontier = self._related_port_ids(frontier, relations) - claimed
        reported = {normalize_librenms_port_id(port.get("port_id")) for port in ports}
        for port_id in sorted(claimed & reported):
            claim_librenms_port_binding(port_id, server_key)

    def _plan_rows(self, owners, choices, assessment, interface_name_field, server_key):
        """Return the state of the locked *owners* and the plan of every row of the snapshot against it."""
        locked = {owner.pk: owner for owner in owners}
        members = self.sync_view_scope(self.object).chassis.attribution_members
        state = interface_state(
            self,
            self.object,
            members=[locked.get(member.pk, member) for member in members],
            visible=owners,
            ports=assessment["ports"],
            server_key=server_key,
        )
        return state, plan_interface_rows(assessment, choices, state, name_field=interface_name_field)

    def _expand_related_rows(self, submitted, relations, ports, plans):
        """
        Return the related rows that the walk adds to the *submitted* rows, and the text of each one that it refuses.

        A row is added, and walked through, only when its plan has an owner that the attempt locked and
        the interface rules allow a write.

        Raises:
            _DuplicatedSelectionError: The walk reaches a port the snapshot holds more than once.

        """

        def refusal(port_id):
            plan = plans.get(port_id)
            if plan is None:
                return "not in the cached LibreNMS data; refresh the data"
            if plan.owner is None or plan.owner_withheld:
                return TARGET_UNAVAILABLE_REASON
            return decision_reason(plan.decision)

        duplicated = _duplicated_port_ids(ports)
        taken, refused, skipped = set(), set(), []
        frontier = {port_id for port_id in submitted if refusal(port_id) is None}
        while frontier:
            related, frontier = self._related_port_ids(frontier, relations), set()
            for port_id in related - submitted - taken - refused:
                if port_id in duplicated:
                    raise _DuplicatedSelectionError(port_id)
                reason = refusal(port_id)
                if reason is None:
                    frontier.add(port_id)
                    continue
                refused.add(port_id)
                name = plans[port_id].label if port_id in plans else None
                skipped.append(f"related row {name or port_id} not synced: {reason}")
            taken |= frontier
        return taken, skipped

    @staticmethod
    def _vlan_scope_warning(rows, submitted, state):
        """Return why the VLANs of the *submitted* rows were not written, or None."""
        owner_ids = {plan.owner.pk for port_id, plan in rows.items() if port_id in submitted and plan.owner is not None}
        scopes = [scope for owner_id, scope in state.vlan_scopes.items() if owner_id in owner_ids]
        if hidden := list(dict.fromkeys(name for scope in scopes for name in scope.hidden_permissions)):
            return (
                f"VLANs were not synced for the selected interfaces: your account is missing "
                f"{', '.join(hidden)}. Existing VLAN assignments were left unchanged."
            )
        if any(scope.incomplete for scope in scopes):
            # A constrained grant passes the permission-name check, so the branch above says nothing.
            return (
                "VLANs were not synced for the selected interfaces: your account cannot view every "
                "VLAN in scope for this device. Existing VLAN assignments were left unchanged."
            )
        return None

    def _lock_owners(self, obj):
        """
        Lock the page object, and for a Device its chassis scope, and set it as ``self.object``.

        Returns:
            tuple: The locked owners that the user may view, or an empty tuple when the page object is unavailable.

        """
        if isinstance(obj, VirtualMachine):
            locked = self.visible_queryset(VirtualMachine).select_for_update(of=("self",)).filter(pk=obj.pk)
            owners = {owner.pk: owner for owner in locked}
        else:
            owners = self._lock_selected_device_targets(obj)
        if obj.pk not in owners:
            return ()
        self.object = owners[obj.pk]
        return tuple(owners.values())

    def _lock_selected_device_targets(self, obj):
        """Lock the page Device and its current chassis scope in the shared lock order."""
        virtual_chassis_id = obj.virtual_chassis_id
        target_ids = {obj.pk}
        if virtual_chassis_id is not None:
            # The id came from obj, which this request already resolved through a scoped queryset.
            locked_chassis = relock_scoped_row(VirtualChassis, pk=virtual_chassis_id)
            if locked_chassis is None:
                return {}
            target_ids.update(Device.objects.filter(virtual_chassis_id=virtual_chassis_id).values_list("pk", flat=True))

        locked = {
            device.pk: device
            for device in self.visible_queryset(Device)
            .select_for_update(of=("self",))
            .filter(pk__in=target_ids)
            .order_by("pk")
        }
        locked_obj = locked.get(obj.pk)
        if locked_obj is None or locked_obj.virtual_chassis_id != virtual_chassis_id:
            return {}
        if virtual_chassis_id is not None:
            locked = {
                device_id: device
                for device_id, device in locked.items()
                if device.virtual_chassis_id == virtual_chassis_id
            }
        return locked

    def _tab_response(self, request, object_type, interface_name_field, server_key):
        """
        Return the interfaces tab after a sync or rebind POST.

        The action URL carries the page query, so both answers keep the tab's filters, page and page
        size. An htmx submit gets the ``#interface-sync-content`` fragment in place, so the scroll
        position survives too. A plain submit gets a redirect to the tab. The tab is rendered from
        ``self.object``: the page object as the sync locked and decided it, so the render reads the
        platform the writer read.

        Args:
            request (HttpRequest): The sync or rebind request.
            object_type (str): ``device`` or ``virtualmachine``.
            interface_name_field (str): Port field that contains the interface name.
            server_key (str | None): The validated POSTed server key, or None when it names no server.

        Returns:
            HttpResponse: The fragment, or a redirect to the interfaces tab.

        """
        obj = self.object
        if not request.htmx:
            url_name = (
                "dcim:device_librenms_sync"
                if object_type == "device"
                else "plugins:netbox_librenms_plugin:vm_librenms_sync"
            )
            changes = {"tab": "interfaces", "interface_name_field": interface_name_field, "server_key": server_key}
            return redirect(page_query_url(request, reverse(url_name, kwargs={"pk": obj.pk}), changes))

        # Imported here: the object_sync views import this module's view stack.
        from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView
        from netbox_librenms_plugin.views.object_sync.vms import VMInterfaceTableView

        tab_view = DeviceInterfaceTableView() if object_type == "device" else VMInterfaceTableView()
        tab_view.setup(request, pk=obj.pk)
        if server_key is None:
            # The same empty tab the refresh renders for a server that is no longer configured.
            server_key = self.active_server_key
            context = {"object": obj, "table": None, "cache_expiry": None, "server_key": None}
        else:
            tab_view.rebind_api_for_server(server_key)
            context = tab_view.get_context_data(request, obj, interface_name_field, server_key)
        return tab_view.render_sync_partial(
            request,
            obj,
            server_key,
            {"interface_sync": context, "interface_name_field": interface_name_field},
        )

    def get_object(self, object_type, object_id):
        """Return the Device or VirtualMachine for the given type and ID (object-scoped)."""
        if object_type == "device":
            return self.visible_object_or_404(Device, pk=object_id)
        if object_type == "virtualmachine":
            return self.visible_object_or_404(VirtualMachine, pk=object_id)
        raise Http404("Invalid object type.")

    def get_selected_port_ids(self, request):
        """Return selected visible LibreNMS port IDs from POST data."""
        # A row's own Sync button wins over the tick boxes: the user pressed one row, not the
        # selection, and the browser submits both. Same shape as the cables tab, so the row goes
        # through this one view with the same permission, cache and duplicate-id checks.
        sync_one = normalize_librenms_port_id(request.POST.get("sync_one"))
        if sync_one is not None:
            return {sync_one}
        visible = {
            port_id
            for raw_port_id in request.POST.getlist("select")
            if (port_id := normalize_librenms_port_id(raw_port_id)) is not None
        }
        if not visible:
            messages.error(request, "No interfaces selected for synchronization.")
            return None
        return visible

    @staticmethod
    def read_assessment(request, obj, server_key):
        """Return the stored interfaces snapshot, assessed for the request, or None after a warning when none is stored."""
        assessment = read_interface_assessment(
            obj, server_key, get_interface_name_field(request, obj), user=request.user
        )
        if assessment is None:
            messages.warning(request, "No cached data found. Please refresh the data before syncing.")
        return assessment


class _RebindRefusedError(Exception):
    """A rebind precondition failed; the message is safe to show the caller."""


def _save_row(row, _mapping_fields=frozenset()):
    """Save the whole rebound row, without the validation the rebind never ran."""
    row.save()
    return row


class RebindInterfacePortView(SyncInterfacesView):
    """
    Move a stale LibreNMS binding to the host row whose reported name the bound interface holds.

    Only the row's port ID comes from the POST. The row, its rejection, the name holder and its
    classification are re-derived from the cached snapshot the same way the sync writer derives them.
    """

    def get_required_permissions_for_object_type(self, object_type):
        """Return the required permissions based on object type."""
        if object_type == "device":
            return [("view", Device), ("change", Interface)]
        if object_type == "virtualmachine":
            return [("view", VirtualMachine), ("change", VMInterface)]
        raise Http404(f"Invalid object type: {object_type}")

    def post(self, request, object_type, object_id):
        """Rebind the interface that holds one host row's reported name to that row's port."""
        self.required_object_permissions = {
            "POST": self.get_required_permissions_for_object_type(object_type),
        }
        if error := self.require_all_permissions("POST"):
            return error

        obj = self.get_object(object_type, object_id)
        self.object = obj
        interface_name_field = get_interface_name_field(request, obj)
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self._tab_response(request, object_type, interface_name_field, None)
        if isinstance(obj, Device) and build_migrated_context(obj, server_key).get("migrated_to_marker"):
            messages.error(request, "This LibreNMS source has been migrated and is read-only.")
            return self._tab_response(request, object_type, interface_name_field, server_key)
        port_id = normalize_librenms_port_id(request.POST.get("rebind_one"))
        expected_port_id = normalize_librenms_port_id(request.POST.get(f"rebind_expected_port_{port_id}"))
        if port_id is None or expected_port_id is None:
            messages.error(request, "The Rebind request is incomplete. Refresh the page and try again.")
            return self._tab_response(request, object_type, interface_name_field, server_key)

        assessment = self.read_assessment(request, obj, server_key)
        if assessment is None:
            return self._tab_response(request, object_type, interface_name_field, server_key)
        try:
            with atomic_with_events():
                interface = self._rebind(assessment, port_id, expected_port_id, interface_name_field, server_key)
        except LibreNMSPortBindingConflict as conflict:
            messages.error(request, str(conflict))
            return self._tab_response(request, object_type, interface_name_field, server_key)
        except _RebindRefusedError as refusal:
            messages.error(request, str(refusal))
            return self._tab_response(request, object_type, interface_name_field, server_key)

        messages.success(
            request,
            f"NetBox interface '{interface.name}' is now bound to LibreNMS port {port_id} instead of port "
            f"{expected_port_id}. Sync the row to update its other fields.",
        )
        transition = schedule_request_cache_mutation(request, obj, SyncTab.INTERFACES, server_key)
        return apply_transition_to_response(
            request, self._tab_response(request, object_type, interface_name_field, server_key), transition
        )

    def _rebind(self, assessment, port_id, expected_port_id, interface_name_field, server_key):
        """
        Read every precondition from the plan of the row under the owner locks, then move the binding.

        Args:
            assessment (dict): The assessed snapshot.
            port_id (int): The submitted row's normalized port ID.
            expected_port_id (int): The holder's port ID that the operator saw and confirmed.
            interface_name_field (str): Port field that contains the selected interface name.
            server_key (str): The active LibreNMS server key.

        Returns:
            Interface | VMInterface: The rebound interface.

        Raises:
            _RebindRefusedError: When a precondition fails.

        """
        rows = [port for port in assessment["ports"] if normalize_librenms_port_id(port.get("port_id")) == port_id]
        if len(rows) != 1 or rows[0].get("_source") == OOB_INVENTORY_SOURCE:
            raise _RebindRefusedError(
                f"LibreNMS port {port_id} is not one host row in the cached data. Refresh the data and try again."
            )
        owners = self._lock_owners(self.object)
        if not owners:
            raise _RebindRefusedError("The interface owner is no longer available.")
        members = {port_id: tuple(self.request.POST.getlist(f"device_selection_{port_id}"))}
        state, plans = self._plan_rows(
            owners, InterfaceChoices(members=members), assessment, interface_name_field, server_key
        )
        plan = plans[port_id]
        if plan.owner is None or plan.owner_withheld:
            raise _RebindRefusedError(f"LibreNMS port {port_id} has no interface owner. Select one and try again.")
        if state.model is Interface and read_mapping(plan.owner).migrated_to(server_key):
            raise _RebindRefusedError("The row's device has been migrated and is read-only.")
        # A rebind writes the interface's binding, so the rules decide the port first.
        rule_refusal = decision_reason(plan.decision)
        if rule_refusal is not None:
            raise _RebindRefusedError(f"Rebind is refused for LibreNMS port {port_id}: {rule_refusal}.")
        owner = plan.name_owner
        if owner is None or plan.name_rejection != REPORTED_NAME_PORT_COLLISION_REASON:
            raise _RebindRefusedError(
                f"No other LibreNMS port holds the reported name of port {port_id}. Refresh the data and try again."
            )
        holder = {state.owner_field: plan.owner.pk, "name": owner.name}
        interface = (
            self.restricted_queryset(state.model, "change").select_for_update(of=("self",)).filter(**holder).first()
        )
        # The row comes from the change scope, so the caller may see the port that a message names.
        if interface is None:
            raise _RebindRefusedError(f"You cannot change NetBox interface '{owner.name}'.")
        current_port_id = normalize_librenms_port_id(read_mapping(interface).own_id(server_key))
        if current_port_id != expected_port_id or owner.port_id != expected_port_id:
            raise _RebindRefusedError(
                f"NetBox interface '{owner.name}' changed after the page was loaded. Refresh the data and try again."
            )
        if owner.status != NAME_OWNER_STALE:
            raise _RebindRefusedError(f"Rebind is refused. {owner.explanation()}")
        claim_librenms_port_binding(port_id, server_key)
        try:
            port_is_bound = find_port_owner(port_id, server=server_key) is not None
        except AmbiguousLibreNMSIdError:
            port_is_bound = True
        if port_is_bound:
            raise _RebindRefusedError(f"LibreNMS port {port_id} is already bound to a NetBox interface.")
        change = assign_port(interface, server_key, port_id)
        if change.after.own_id(server_key) != port_id:
            raise _RebindRefusedError(
                f"NetBox interface '{owner.name}' stores its LibreNMS ID in the legacy format. Convert it first."
            )
        interface.snapshot()
        persist_mapping(interface, change, write=_save_row)
        if not saved_in_scope(interface, self.request.user, "change"):
            raise _RebindRefusedError(
                f"You cannot change NetBox interface '{owner.name}': "
                "the rebound interface is outside your change permission constraints."
            )
        return interface


class DeleteNetBoxInterfacesView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    CacheMixin,
    View,
):
    """Delete interfaces that exist only in NetBox."""

    DROP_SYNC_SUBJECT_CLAIM_WITHOUT_SERVER = True
    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    def get_required_permissions_for_object_type(self, object_type):
        """Return the required permissions based on object type."""
        # The owner is resolved through a restricted queryset, so its view permission is stated
        # here too (mirroring SyncInterfacesView): a missing grant is a 403, not a bare 404.
        if object_type == "device":
            return [("view", Device), ("delete", Interface)]
        elif object_type == "virtualmachine":
            return [("view", VirtualMachine), ("delete", VMInterface)]
        else:
            raise Http404(f"Invalid object type: {object_type}")

    def post(self, request, object_type, object_id):
        """Delete selected NetBox-only interfaces not present in LibreNMS."""
        # Set permissions dynamically based on object type
        self.required_object_permissions = {
            "POST": self.get_required_permissions_for_object_type(object_type),
        }

        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions_json("POST"):
            return error

        if object_type == "device":
            obj = self.visible_object_or_404(Device, pk=object_id)
        elif object_type == "virtualmachine":
            obj = self.visible_object_or_404(VirtualMachine, pk=object_id)
        else:
            return JsonResponse({"error": "Invalid object type"}, status=400)

        server_key = self.resolve_posted_server_key_or_none(request.POST)

        interface_ids = request.POST.getlist("interface_ids")

        if not interface_ids:
            return JsonResponse({"error": "No interfaces selected for deletion"}, status=400)
        if not all(interface_id.isdecimal() for interface_id in interface_ids):
            return JsonResponse({"error": "Interface IDs must be integers"}, status=400)

        try:
            deleted_count, errors = run_transaction(partial(self._delete_attempt, obj, object_type, interface_ids))
        except Exception as exc:
            if classify_conflict(exc):
                raise
            if isinstance(exc, CommittedFollowUpError):
                raise
            logger.exception("Interface deletion for %s %s failed", object_type, obj.pk)
            return JsonResponse(
                {"error": "No interfaces were deleted. Refresh the data and try again."},
                status=409,
            )

        response_data = {
            "status": "success",
            "deleted_count": deleted_count,
            "message": f"Successfully deleted {deleted_count} interface(s)",
        }

        if errors:
            response_data["errors"] = errors
            response_data["message"] += f" with {len(errors)} error(s)"

        if deleted_count and server_key:
            schedule_request_cache_mutation(
                request,
                obj,
                SyncTab.INTERFACES,
                server_key,
                source_fragment_required=True,
            )
        return apply_request_cache_transition(request, JsonResponse(response_data))

    def _deletable_interface(self, model, interface_id):
        """Return the *model* interface *interface_id* that the user may delete and see."""
        return (
            self.restricted_queryset(model, "delete")
            .filter(pk__in=self.visible_queryset(model).values("pk"))
            .get(id=interface_id)
        )

    def _delete_attempt(self, obj, object_type, interface_ids):
        """
        Delete the selected interfaces of *obj*; return the deleted count and the per-row errors.

        ``run_transaction`` calls this once for each attempt, so each call builds its own count and errors.
        """
        deleted_count = 0
        errors = []
        for interface_id in interface_ids:
            try:
                if object_type == "device":
                    # Scoped by "delete" and the view scope: an interface the user cannot see reads as missing.
                    interface = self._deletable_interface(Interface, interface_id)
                    scope = self.sync_view_scope(obj)
                    if interface.device_id not in scope.chassis.visible_ids:
                        # An interface on a device the user cannot view reads as missing.
                        if isinstance(scope.owner(Device, interface.device_id), Withheld):
                            raise Interface.DoesNotExist
                        errors.append(
                            f"Interface {interface.name} does not belong to this device or its virtual chassis"
                            if obj.virtual_chassis_id
                            else f"Interface {interface.name} does not belong to this device"
                        )
                        continue
                else:
                    interface = self._deletable_interface(VMInterface, interface_id)
                    if interface.virtual_machine_id != obj.id:
                        # An interface on a virtual machine the user cannot view reads as missing.
                        if isinstance(
                            self.sync_view_scope(obj).owner(VirtualMachine, interface.virtual_machine_id), Withheld
                        ):
                            raise VMInterface.DoesNotExist
                        errors.append(f"Interface {interface.name} does not belong to this virtual machine")
                        continue
            except (Interface.DoesNotExist, VMInterface.DoesNotExist):
                errors.append(f"Interface with ID {interface_id} not found")
                continue
            interface.delete()
            deleted_count += 1
        return deleted_count, errors


def _lock_relationship_scope(obj, owner_queryset):
    """Lock an object's current relationship scope and recheck owner visibility."""
    if isinstance(obj, Device):
        virtual_chassis_id = obj.virtual_chassis_id
        device_ids = {obj.pk}
        if virtual_chassis_id is not None:
            # The id came from obj, which this request already resolved through a scoped queryset.
            locked_chassis = relock_scoped_row(VirtualChassis, pk=virtual_chassis_id)
            if locked_chassis is None:
                return None, set()
            device_ids.update(Device.objects.filter(virtual_chassis_id=virtual_chassis_id).values_list("pk", flat=True))
        locked = {
            device.pk: device
            for device in Device.objects.select_for_update(of=("self",)).filter(pk__in=device_ids).order_by("pk")
        }
        locked_obj = locked.get(obj.pk)
        if locked_obj is None or locked_obj.virtual_chassis_id != virtual_chassis_id:
            return None, set()
        if not owner_queryset.filter(pk=locked_obj.pk).exists():
            return None, set()
        return locked_obj, set(locked)
    if isinstance(obj, VirtualMachine):
        locked_obj = VirtualMachine.objects.select_for_update(of=("self",)).filter(pk=obj.pk).first()
        if locked_obj is not None and not owner_queryset.filter(pk=locked_obj.pk).exists():
            return None, set()
        return locked_obj, set()
    return None, set()


def _build_locked_relationship_indexes(
    obj,
    server_key,
    locked_device_ids,
    permitted,
    candidate_q,
):
    """
    Lock candidate interfaces, then derive the permission indexes from *permitted*.

    *permitted* takes a set of candidate pks and returns the pks that the user may view and the pks
    that the user may change. It is called before the row locks and again for the locked rows.

    Returns:
        tuple: The catalog, source and related indexes, the name of each locked row that the user
            may view by pk, and the pks of the locked rows that the user may change.

    """
    candidate_ids = set(interface_queryset_for_object(obj).filter(candidate_q).values_list("pk", flat=True))
    catalog_index = build_interface_index(
        obj,
        server_key,
        allowed_ids=candidate_ids,
    )
    if isinstance(obj, Device):
        locked_ids = {
            interface.pk
            for interfaces in catalog_index["by_name"].values()
            for interface in interfaces
            if interface.device_id in locked_device_ids
        }
        catalog_index = filter_interface_index(catalog_index, locked_ids)
        candidate_ids &= locked_ids

    # Lock only rows the user could act on before the wait, then ask *permitted* again for their
    # locked state. The catalog stays unfiltered so hidden duplicate IDs and names still make
    # resolution fail closed without locking rows that were never permitted.
    prelock_viewable_ids, prelock_changeable_ids = permitted(candidate_ids)
    prelock_permitted_ids = prelock_viewable_ids | prelock_changeable_ids
    locked_index = build_interface_index(
        obj,
        server_key,
        lock=True,
        allowed_ids=prelock_permitted_ids,
    )
    viewable_ids, changeable_ids = permitted(prelock_permitted_ids)
    related_index = filter_interface_index(locked_index, viewable_ids | changeable_ids)
    source_index = filter_interface_index(related_index, changeable_ids)
    viewable_names = {
        interface.pk: interface.name
        for interfaces in related_index["by_name"].values()
        for interface in interfaces
        if interface.pk in viewable_ids
    }
    return catalog_index, source_index, related_index, viewable_names, changeable_ids


def _user_scope(obj, user, locked_device_ids):
    """
    Return a *permitted* function that reads the view and change scopes of *user* each time it is called.

    A constrained grant can stop matching while a transaction waits for a row lock, so a view that
    does not select its rows before its writes reads the scopes again for the locked rows.
    """
    actionable_owner_ids = None
    if isinstance(obj, Device):
        actionable_owner_ids = set(
            visible_to(Device.objects.all(), user).filter(pk__in=locked_device_ids).values_list("pk", flat=True)
        )

    def permitted(pks):
        candidates = interface_queryset_for_object(obj).filter(pk__in=pks)
        if actionable_owner_ids is not None:
            candidates = candidates.filter(device_id__in=actionable_owner_ids)
        return (
            set(visible_to(candidates, user).values_list("pk", flat=True)),
            set(candidates.restrict(user, "change").values_list("pk", flat=True)),
        )

    return permitted


def _relationship_selection(obj, locked_device_ids, viewable_names, changeable_ids):
    """Return the ``_RowSelection`` of a single-row link from the scopes read for its locked rows."""
    if isinstance(obj, Device):
        return _RowSelection(Interface, frozenset(changeable_ids), viewable_names)
    return _RowSelection(VMInterface, frozenset(changeable_ids), viewable_names)


@dataclass(frozen=True)
class _RelationshipLink:
    """The link that one attempt of a single-row relationship sync made."""

    obj: Device | VirtualMachine
    source: Interface | VMInterface
    related: Interface | VMInterface
    changed: bool


def _relationship_decisions(rules, *ends):
    """
    Decide each ``(port, interface)`` end of a relationship edge for an interface write.

    Each end reads the platform of the object that owns its interface.

    Args:
        rules (InterfaceRuleMatcher): The request's rule snapshot.
        *ends (tuple): ``(port record or None, interface)`` per end.

    Returns:
        tuple: The decisions (None when an end is blocked), the first blocked interface, and why.

    """
    decisions = []
    for port, interface in ends:
        if port is None:
            return None, interface, "not in the cached LibreNMS data; refresh the data"
        decision = rules.check_interface_write(port, platform_id=interface_owner_platform_id(interface))
        reason = decision_reason(decision)
        if reason is not None:
            return None, interface, reason
        decisions.append(decision)
    return tuple(decisions), None, None


class _BaseRelationshipSyncView(
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    LibreNMSAPIMixin,
    CacheMixin,
    View,
):
    """
    Shared skeleton for the inline single-row relationship-sync endpoints.

    The LAG, parent, and bridge views share the permission gate, current-cache
    edge validation, stable port ID resolution, and one transactional write path. They differ
    only in the FK attribute, POST field, wording, VM support, and preparation hooks. Keeping
    one flow here stops the endpoints drifting (a fix to the resolve/validate/persist
    sequence applies once, not twice).

    Subclass contract (class attributes):
        relation_field   -- the interface FK attribute set ("lag" | "parent" | "bridge").
        related_port_param -- the POST field carrying the related port ID.
        relation_label   -- human label in messages.
        source_label / related_label -- the two interfaces' roles ("Member"/"Aggregate",
            "Child"/"Parent"), used in the resolution error prefixes.
        supports_vm      -- whether VMInterface is a valid target (parent: yes; lag: no,
            VMInterface has no `lag` field).
    """

    relation_field: str
    related_port_param: str
    relation_label: str
    source_label: str
    related_label: str
    supports_vm: bool = False
    # A fetch() caller reads the answer, so the middleware answers with a JSON error.
    answers_json = True

    @staticmethod
    def _migrated_donor_error(obj, server_key):
        """Return a conflict response when a migrated Device is read-only."""
        if isinstance(obj, Device) and build_migrated_context(obj, server_key).get("migrated_to_marker"):
            return JsonResponse(
                {"error": "This LibreNMS source has been migrated and is read-only."},
                status=409,
            )
        return None

    def _required_permissions(self, object_type):
        """Object-type-scoped POST permissions; raise Http404 for an unsupported type."""
        if object_type == "device":
            return {"POST": [("view", Device), ("change", Interface)]}
        if object_type == "virtualmachine" and self.supports_vm:
            return {"POST": [("view", VirtualMachine), ("change", VMInterface)]}
        if object_type == "virtualmachine":
            # VMInterface has no `lag` field, so LAG membership sync is device-only. Reject up
            # front rather than resolving a VM and failing later on a mismatched permission.
            raise Http404(f"{self.relation_label} sync is only supported for device interfaces.")
        raise Http404("Invalid object type.")

    def _get_object(self, object_type, object_id):
        # The button of a row names the row's owner, which the table shows by the same scope (view or change).
        if object_type == "device":
            return self.visible_object_or_404(Device, pk=object_id)
        if object_type == "virtualmachine" and self.supports_vm:
            return self.visible_object_or_404(VirtualMachine, pk=object_id)
        raise Http404("Invalid object type.")

    def _prepare_related(self, related_iface):
        """
        Prepare the related interface in memory before the source is validated.

        Returns a no-arg callable that persists that mutation (invoked only after the source
        interface validates) or None when there's nothing to do. SyncInterfaceLagView
        overrides this to bump the aggregate's type to 'lag'; parent has no equivalent.

        Args:
            related_iface (Interface | VMInterface): The related interface that a subclass can prepare.

        """
        return None

    def _prepare_source(self, source_iface):
        """Prepare the source interface before validation when a subclass requires it."""
        return None

    def _related_needs_preparation(self, related_iface):
        """Report whether _prepare_related has work to do on an already-linked pair."""
        return False

    def _source_needs_preparation(self, source_iface):
        """Return whether source preparation must repair an existing relationship."""
        return False

    def _promotion_conflict(self, source_iface, related_iface, decisions):
        """Return ``(interface, reason)`` when a needed promotion would override a Set type rule."""
        return None

    def _get_current_edge(self, obj, server_key, request, port_id, related_port_id):
        """Return the current snapshot edge rows and safe name hints, or ``None`` when stale."""
        interface_name_field = get_interface_name_field(request, obj)
        assessment = read_interface_assessment(obj, server_key, interface_name_field, user=request.user)
        if assessment is None:
            return None
        ports = assessment["ports"]
        relationships = assessment["port_stack_relationships"]
        lag_members, sub_interfaces, bridge_members = normalize_relationship_maps(relationships)
        edges = {
            "lag": lag_members,
            "parent": sub_interfaces,
            "bridge": bridge_members,
        }[self.relation_field]
        source_id = normalize_librenms_port_id(port_id)
        related_id = normalize_librenms_port_id(related_port_id)
        if source_id is None or related_id is None or edges.get(source_id) != related_id:
            return None

        ports_by_id = {}
        duplicate_port_ids = set()
        for port in ports:
            normalized_id = normalize_librenms_port_id(port.get("port_id"))
            if port.get("_source") == OOB_INVENTORY_SOURCE or normalized_id is None:
                continue
            if normalized_id in ports_by_id:
                duplicate_port_ids.add(normalized_id)
            else:
                ports_by_id[normalized_id] = port
        if source_id in duplicate_port_ids or related_id in duplicate_port_ids:
            return None
        source_port = ports_by_id.get(source_id)
        related_port = ports_by_id.get(related_id)
        if source_port is None or related_port is None:
            return None

        _unique_host_port_ids, unambiguous_name_port_ids = get_interface_port_identity_sets(ports, interface_name_field)
        source_name = ""
        if source_id in unambiguous_name_port_ids:
            source_name = source_port.get(interface_name_field) or ""
        related_name = ""
        if related_id in unambiguous_name_port_ids:
            related_name = related_port.get(interface_name_field) or ""
        return source_port, related_port, source_name, related_name, interface_name_field

    def post(self, request, object_type, object_id):
        # Set the object-type-scoped permissions BEFORE the gate (an unsupported type raises
        # Http404 here). JSON endpoint: require_all_permissions would return the mixin's
        # HTML/redirect on denial, breaking the fetch() caller, so use the _json variant.
        self.required_object_permissions = self._required_permissions(object_type)
        if error := self.require_all_permissions_json("POST"):
            return error

        obj = self._get_object(object_type, object_id)
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            return JsonResponse({"error": "Selected LibreNMS server is no longer configured."}, status=400)
        if error := self._migrated_donor_error(obj, server_key):
            return error
        port_id = request.POST.get("port_id", "").strip()
        related_port_id = request.POST.get(self.related_port_param, "").strip()

        if not port_id or not related_port_id:
            return JsonResponse({"error": f"port_id and {self.related_port_param} are required"}, status=400)

        current_edge = self._get_current_edge(obj, server_key, request, port_id, related_port_id)
        if current_edge is None:
            return JsonResponse(
                {"error": "The LibreNMS relationship changed or expired. Refresh and retry."},
                status=409,
            )

        # The IntegrityError handler sits OUTSIDE the transaction: a concurrent conflict (e.g. the
        # related interface deleted in the validate/write TOCTOU window) raises either at the
        # failed statement or, for Django's INITIALLY DEFERRED Postgres FKs, at the runner's
        # constraint check. Both roll the attempt back and become a JSON 409 instead of an
        # unhandled 500 to the fetch() caller, mirroring the bulk sync (interface_apply).
        try:
            outcome = run_transaction(
                lambda: self._link_attempt(request, obj, server_key, port_id, related_port_id, current_edge)
            )
        except _RowsOutsideScopeError as refused:
            return JsonResponse({"error": refused.user_message}, status=403)
        except IntegrityError as exc:
            source_iface, related_iface = self._attempt_ends
            logger.warning(
                "%s link hit a concurrent DB conflict (%s -> %s): %s",
                self.relation_label,
                getattr(source_iface, "name", self.source_label.lower()),
                getattr(related_iface, "name", self.related_label.lower()),
                exc,
            )
            source_text, related_text = self._attempt_texts
            return JsonResponse(
                {
                    "error": (
                        f"Cannot link {source_text} to {self.relation_label} {related_text}: "
                        "a concurrent change interrupted the update. Refresh and retry."
                    )
                },
                status=409,
            )
        if isinstance(outcome, JsonResponse):
            return outcome

        if outcome.changed:
            schedule_request_cache_mutation(
                request,
                outcome.obj,
                SyncTab.INTERFACES,
                server_key,
                source_fragment_required=True,
            )
        response = JsonResponse(
            {
                "status": "success",
                "message": f"Linked {self._attempt_texts[0]} to {self.relation_label} {self._attempt_texts[1]}",
            }
        )
        return apply_request_cache_transition(request, response)

    def _link_attempt(self, request, obj, server_key, port_id, related_port_id, current_edge):
        """
        Run one attempt of the link transaction, and return its answer or the link that it wrote.

        ``run_transaction`` calls this once for each attempt, and each attempt locks and reads its
        rows again. The attempt reads its selection under the owner and row locks, before its first
        write: the rows that it may change and the name of each row that the user may view. After
        the last write, ``_RowSelection.check_writes`` refuses the whole attempt when a written row is
        outside the user's change scope or the selection. The refusal rolls back every write and
        the NetBox events of the writes.

        Args:
            request (HttpRequest): The POST request.
            obj (Device | VirtualMachine): The owner that the request resolved through the view scope.
            server_key (str): The validated POSTed server key.
            port_id (str): The posted port ID of the source interface.
            related_port_id (str): The posted port ID of the related interface.
            current_edge (tuple): The cached edge rows and name hints from ``_get_current_edge``.

        Returns:
            JsonResponse | _RelationshipLink: The answer of an attempt that stopped before its
                first write, or the link that the attempt made.

        Raises:
            _RowsOutsideScopeError: A written row is outside the user's change scope or the selection.

        """
        source_port, related_port, source_name, related_name, _interface_name_field = current_edge
        # The ends of this attempt and their texts, for the answers that post() gives after the transaction.
        self._attempt_ends = (None, None)
        self._attempt_texts = (self.source_label.lower(), self.related_label.lower())
        obj, locked_device_ids = _lock_relationship_scope(
            obj,
            self.visible_queryset(type(obj)),
        )
        if obj is None:
            return JsonResponse(
                {"error": "The interface owner changed concurrently. Refresh and retry."},
                status=409,
            )
        if error := self._migrated_donor_error(obj, server_key):
            return error

        candidate_q = relationship_candidate_q(
            VMInterface if isinstance(obj, VirtualMachine) else Interface,
            server_key,
            (source_port.get("port_id"), related_port.get("port_id")),
            (source_name, related_name),
        )
        catalog_index, source_index, related_index, viewable_names, changeable_ids = _build_locked_relationship_indexes(
            obj,
            server_key,
            locked_device_ids,
            _user_scope(obj, request.user, locked_device_ids),
            candidate_q,
        )
        selection = _relationship_selection(obj, locked_device_ids, viewable_names, changeable_ids)

        _, err = resolve_interface_by_port_id(
            obj,
            port_id,
            server_key,
            name_hint=source_name,
            expected_owner=interface_owner_for_object(obj),
            index=catalog_index,
        )
        if err:
            return JsonResponse({"error": f"{self.source_label} interface: {err}"}, status=404)
        source_iface, err = resolve_interface_by_port_id(
            obj,
            port_id,
            server_key,
            name_hint=source_name,
            expected_owner=interface_owner_for_object(obj),
            index=source_index,
        )
        if err:
            return JsonResponse({"error": f"{self.source_label} interface: {err}"}, status=404)

        _, err = resolve_interface_by_port_id(
            obj,
            related_port_id,
            server_key,
            name_hint=related_name,
            index=catalog_index,
        )
        if err:
            return JsonResponse({"error": f"{self.related_label} interface: {err}"}, status=404)
        related_iface, err = resolve_interface_by_port_id(
            obj,
            related_port_id,
            server_key,
            name_hint=related_name,
            index=related_index,
        )
        if err:
            return JsonResponse({"error": f"{self.related_label} interface: {err}"}, status=404)
        self._attempt_ends = (source_iface, related_iface)
        self._attempt_texts = source_text, related_text = selection.shown(source_iface), selection.shown(related_iface)
        decisions, blocked_end, reason = _relationship_decisions(
            interface_rules_for_request(request), (source_port, source_iface), (related_port, related_iface)
        )
        if reason is None and (conflict := self._promotion_conflict(source_iface, related_iface, decisions)):
            blocked_end, reason = conflict
        if reason is not None:
            return JsonResponse(
                {
                    "error": (
                        f"Cannot link {source_text} to {self.relation_label} {related_text}; "
                        f"{selection.shown(blocked_end)}: {reason}."
                    )
                },
                status=409,
            )
        if self.relation_field == "lag" and related_iface.type != "lag" and not selection.may_change(related_iface):
            return JsonResponse(
                {"error": "Aggregate interface cannot be changed to type LAG."},
                status=403,
            )

        # Validate before persisting: a crafted POST with port_id == related_port_id
        # resolves source == related, so clean() rejects the resulting
        # self-relationship. The shared helper sets the FK, runs
        # _prepare_related (e.g. the aggregate's type=lag, persisted only on success), and
        # saves with update_fields.
        relationship_changed = False
        with collect_component_writes(request.user) as writes:
            try:
                if (
                    getattr(source_iface, f"{self.relation_field}_id") != related_iface.pk
                    or self._related_needs_preparation(related_iface)
                    or self._source_needs_preparation(source_iface)
                ):
                    apply_interface_relationship(
                        source_iface,
                        self.relation_field,
                        related_iface,
                        self._prepare_related,
                        self._prepare_source,
                    )
                    relationship_changed = True
            except ValidationError as exc:
                # Log the validation detail server-side and return a fixed message — don't echo
                # exception text to the client (CodeQL py/stack-trace-exposure). The
                # detail can include a self-link, incompatible types, or invalid chassis scope.
                logger.warning(
                    "%s link validation failed (%s -> %s): %s",
                    self.relation_label,
                    source_iface.name,
                    related_iface.name,
                    validation_error_detail(exc),
                )
                return JsonResponse(
                    {
                        "error": (
                            f"Cannot link {source_text} to {self.relation_label} {related_text}: "
                            f"NetBox rejected the {self.relation_label} relationship. Check the interface "
                            "types, chassis membership, and that the two interfaces are not the same interface."
                        )
                    },
                    status=409,
                )
        selection.check_writes(writes)
        if relationship_changed:
            log_write("Set %s.%s = %s", source_iface.name, self.relation_field, related_iface.name)
        return _RelationshipLink(obj=obj, source=source_iface, related=related_iface, changed=relationship_changed)


class SyncInterfaceLagView(_BaseRelationshipSyncView):
    """Set Interface.lag (member -> aggregate) based on LibreNMS port_stack data."""

    # Permissions are resolved per object_type in the shared post().
    relation_field = "lag"
    related_port_param = "lag_port_id"
    relation_label = "LAG"
    source_label = "Member"
    related_label = "Aggregate"
    supports_vm = False  # VMInterface has no `lag` field

    def _prepare_related(self, related_iface):
        """Promote the aggregate to type=lag; NetBox's clean() accepts a link to any type."""
        # Single-row endpoint: no aggregate reuse across rows, so no restore needed.
        return promote_lag_aggregate(related_iface, with_restore=False)

    def _related_needs_preparation(self, related_iface):
        """Check whether the aggregate needs promotion back to a LAG type."""
        return lag_aggregate_needs_promotion(related_iface)

    def _promotion_conflict(self, source_iface, related_iface, decisions):
        """Refuse a promotion to LAG that a Set type rule on the aggregate contradicts."""
        conflict = promotion_conflict(decisions[1], "lag") if lag_aggregate_needs_promotion(related_iface) else None
        return (related_iface, conflict) if conflict else None


class SyncInterfaceParentView(_BaseRelationshipSyncView):
    """Set Interface.parent (sub-interface -> parent) based on LibreNMS port_stack data."""

    # Both Devices (Interface) and VMs (VMInterface, which also has a parent field) are
    # supported; permissions are resolved per object_type in the shared post().
    relation_field = "parent"
    related_port_param = "parent_port_id"
    relation_label = "parent"
    source_label = "Child"
    related_label = "Parent"
    supports_vm = True

    def _prepare_source(self, source_iface):
        """Promote a non-channel device interface so NetBox accepts its parent."""
        return promote_parent_child(source_iface, with_restore=False)

    def _source_needs_preparation(self, source_iface):
        """Repair a parent child that was edited back to a physical type."""
        return parent_child_needs_promotion(source_iface)

    def _promotion_conflict(self, source_iface, related_iface, decisions):
        """Refuse a promotion to virtual that a Set type rule on the child contradicts."""
        conflict = promotion_conflict(decisions[0], "virtual") if parent_child_needs_promotion(source_iface) else None
        return (source_iface, conflict) if conflict else None


class SyncInterfaceBridgeView(_BaseRelationshipSyncView):
    """Set Interface.bridge or VMInterface.bridge from LibreNMS port-stack data."""

    relation_field = "bridge"
    related_port_param = "bridge_port_id"
    relation_label = "bridge"
    source_label = "Member"
    related_label = "Bridge"
    supports_vm = True
