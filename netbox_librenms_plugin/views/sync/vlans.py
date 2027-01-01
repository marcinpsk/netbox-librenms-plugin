import json
from dataclasses import dataclass, field
from functools import partial

from dcim.models import Device
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from ipam.models import VLAN, VLANGroup
from utilities.exceptions import PermissionsViolation

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.vlans import (
    GLOBAL,
    VLANCreate,
    VLANUpdate,
    build_operation,
    choice_group,
    group_ranks,
    resolve_vlan,
    scope_choice,
)
from netbox_librenms_plugin.selection_draft import DraftConflict, Intent
from netbox_librenms_plugin.sync_cache import (
    SyncTab,
    apply_request_cache_transition,
    schedule_request_cache_mutation,
)
from netbox_librenms_plugin.sync_query import page_query_url
from netbox_librenms_plugin.sync_rows import RESULTS_STALE_EVENT
from netbox_librenms_plugin.transactions import atomic_with_events, row_savepoint, saved_in_scope
from netbox_librenms_plugin.utils import (
    acquire_advisory_transaction_lock,
    index_vlan_source_rows,
    normalize_vlan_vid,
    vlan_source_namer,
)
from netbox_librenms_plugin.views.base.draft_views import DraftSubmitMixin
from netbox_librenms_plugin.views.base.vlan_table_view import VLAN_DRAFT, VLANRowsMixin, chosen_scopes
from netbox_librenms_plugin.views.object_sync.devices import DeviceLibreNMSSyncView
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    relock_scoped_row,
)

_INVALID_CONFIRMATION = "VLAN confirmation is invalid or has expired. Refresh the VLAN data and try again."
# The submit names another draft or revision than the user's draft has now.
SELECTION_CHANGED = (
    "The selection changed in another window, or the VLAN data was refreshed. Review the tab and sync again."
)
# A row action of a page that does not show the row as it is now.
ROW_CHANGED = "The VLAN changed after the page showed it, so it was not synced. Review the row and sync it again."


@dataclass
class _VLANSyncOutcome:
    """Collect the observable outcomes of one VLAN synchronization request."""

    created_count: int = 0
    updated_count: int = 0
    skipped_count: int = 0
    permission_skipped_count: int = 0
    concurrent_change_count: int = 0
    invalid_name_count: int = 0
    name_taken_count: int = 0
    add_permission_skipped_count: int = 0
    confirmation_error_count: int = 0
    rolled_back_count: int = 0
    conflicts: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # The row keys of the operations that hold now: written, or unchanged.
    written: set[str] = field(default_factory=set)
    # Whether the transaction of these writes committed.
    committed: bool = False

    _SUCCESSES = ("created_count", "updated_count", "skipped_count")

    def note_commit(self):
        """Note that the writes of this request committed."""
        self.committed = True

    def absorb(self, group, *, written):
        """Add the outcome of one dependency group; a group rolled back keeps only its failures."""
        for counter in (name for name in self.__dataclass_fields__ if name.endswith("_count")):
            if written or counter not in self._SUCCESSES:
                setattr(self, counter, getattr(self, counter) + getattr(group, counter))
        self.errors.extend(group.errors)
        if written:
            self.written |= group.written

    def success_parts(self):
        """Return summary fragments for successful synchronization outcomes."""
        parts = []
        if self.created_count:
            parts.append(f"{self.created_count} created")
        if self.updated_count:
            parts.append(f"{self.updated_count} updated")
        if self.skipped_count:
            parts.append(f"{self.skipped_count} unchanged")
        return parts

    def skip_reasons(self):
        """Return summary fragments for rejected synchronization outcomes."""
        reasons = []
        if self.permission_skipped_count:
            reasons.append(f"{self.permission_skipped_count} skipped (change permission missing)")
        if self.add_permission_skipped_count:
            reasons.append(f"{self.add_permission_skipped_count} skipped (add permission constraints)")
        if self.concurrent_change_count:
            reasons.append(f"{self.concurrent_change_count} skipped (concurrent VLAN change)")
        if self.invalid_name_count:
            reasons.append(f"{self.invalid_name_count} skipped (invalid VLAN name)")
        if self.name_taken_count:
            reasons.append(f"{self.name_taken_count} skipped (VLAN name already in the group)")
        if self.confirmation_error_count:
            reasons.append(f"{self.confirmation_error_count} skipped (confirmation no longer current)")
        if self.rolled_back_count:
            reasons.append(f"{self.rolled_back_count} skipped (another change of the group failed)")
        return reasons


class _GroupRolledBack(Exception):
    """A member of a dependency group failed, so the group's savepoint rolls back every member."""


def _acquire_global_vlan_locks(vids):
    """Lock global VLAN VIDs in stable order for the current transaction."""
    for vid in sorted(set(vids)):
        acquire_advisory_transaction_lock(f"netbox-librenms-plugin:global-vlan:{vid}")


class SyncVLANsView(
    DraftSubmitMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
    VLANRowsMixin,
    LibreNMSAPIMixin,
    CacheMixin,
    View,
):
    """Create or update NetBox VLANs from a LibreNMS source snapshot."""

    draft_tab = VLAN_DRAFT
    confirmation_policy = VLAN_DRAFT.policy
    required_object_permissions = {
        "POST": [
            # The owner device is resolved through a restricted queryset (see get_object), so
            # state that read here: a missing grant is an explicit 403, not a 404 at the lookup.
            ("view", Device),
            ("add", VLAN),
            ("change", VLAN),
        ],
    }

    def _required_post_permissions(self, request, tokens=()):
        """Require VLANGroup access when a token (posted, or in *tokens*), or a reviewed row, names a group."""
        permissions = list(type(self).required_object_permissions["POST"])
        tokens = [*request.POST.getlist(intent.FIELD), *request.POST.getlist("evidence"), *tokens]
        operations = intent.signed_operations(tokens, policy=VLAN_DRAFT.policy)
        reviewed = [request.POST.get(f"vlan_group_{vid}") for vid in self._reviewed_vids(request)[0]]
        if any(operation.choices.group is not None for operation in operations) or any(
            choice not in (None, GLOBAL) for choice in reviewed
        ):
            permissions.append(("view", VLANGroup))
        return permissions

    @staticmethod
    def _reviewed_vids(request):
        """Return the canonical VIDs that a review request names, and the values that name no VID."""
        if not request.POST.get("review_choices"):
            return [], []
        vids, invalid = [], []
        for value in request.POST.getlist("select"):
            vid = normalize_vlan_vid(value)
            if vid is None:
                invalid.append(value)
            elif vid not in vids:
                vids.append(vid)
        return vids, invalid

    def post(self, request, object_type: str, object_id: int):
        """
        Process sync request.

        Expected POST data:
        - action: 'create_vlans'
        - A bulk submit: draft_id and expected_revision, with what the page shows (shown, checked and hidden_rows)
        - A row action: sync_one with the row's VID, its token (evidence), draft_id and expected_revision
        - The dialog of a disclosure or a review: confirmation_intent, the token of each checked change, and
          confirm_conflicts: '1' to apply the renames that it showed

        Args:
            request (HttpRequest): The request that contains the VLAN synchronization data.
            object_type (str): The type of the target object.
            object_id (int): The target object's ID.

        Returns:
            HttpResponse: A permission error, a confirmation disclosure, or the answer of the tab.

        Raises:
            Http404: If the object type is invalid or no permitted device matches the object ID.

        """
        self.required_object_permissions = {"POST": self._required_post_permissions(request)}

        # Check both plugin write and NetBox object permissions
        if error := self.require_all_permissions("POST"):
            return error

        obj = self.get_object(object_type, object_id)
        # Use the exact server the user was viewing; an unknown, malformed or repeated key writes nothing.
        self._post_server_key = self.rebind_api_for_posted_server(request.POST)
        if self._post_server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self._tab_answer(obj)
        if request.POST.get("action") == "create_vlans":
            return self._handle_create_vlans(request, obj, object_type)
        messages.error(request, "Invalid action specified.")
        return self._tab_answer(obj)

    def get_object(self, object_type: str, object_id: int):
        """Get the target object (Device or VM)."""
        if object_type == "device":
            return self.visible_object_or_404(Device, pk=object_id)
        raise Http404("Invalid object type.")

    def _tab_answer(self, obj, draft=None):
        """
        Answer an action of the VLANs tab in place (see ``in_place_answer``); a plain POST is redirected to the tab.

        A confirmation posts from the dialog, which its answer closes.
        """
        if not self.request.htmx:
            return redirect(self.get_vlan_tab_url(obj))
        return self.in_place_answer(
            self.request, draft, closes_dialog=self.request.POST.get("confirm_conflicts") == "1"
        )

    def get_vlan_tab_url(self, obj) -> str:
        """Return the URL for the VLAN synchronization tab, with the page query the request carries."""
        server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
        # The action URL carries the page query, so the tab comes back with every tab's filters and page.
        return page_query_url(
            self.request,
            reverse("dcim:device_librenms_sync", kwargs={"pk": obj.pk}),
            {"tab": "vlans", "server_key": server_key},
        )

    def _render_conflicts(self, request, conflicts, obj, object_type, *, review=False):
        """Render VLAN rename disclosures, or a review of chosen operations, for an HTMX or native submission."""
        context = {
            "conflicts": conflicts,
            "review": review,
            "object_type": object_type,
            "object": obj,
            "server_key": self._post_server_key,
            "cancel_url": self.get_vlan_tab_url(obj),
        }
        if request.htmx:
            template_name = "netbox_librenms_plugin/htmx/vlan_conflicts.html"
        else:
            context["full_page"] = True
            # NetBox marks a tab active only for the same ViewTab instance.
            context["tab"] = DeviceLibreNMSSyncView.tab
            template_name = "netbox_librenms_plugin/vlan_conflicts_page.html"
        return render(request, template_name, context)

    def _rebuild(self, approved, *, obj):
        """Lock the scope of every approved VLAN operation and rebuild each one from current state."""
        # Device first: a mapping change waits for these writes, and an interface sync locks its device before its VLANs.
        relock_scoped_row(Device, pk=obj.pk)
        _acquire_global_vlan_locks(operation.identity.vid for operation in approved if operation.choices.group is None)
        # The group row lock keeps a chosen group, and the absence of a VID in it, until the writes commit.
        group_pks = {operation.choices.group for operation in approved} - {None}
        locked_groups = set(
            self.restricted_queryset(VLANGroup)
            .select_for_update(of=("self",))
            .filter(pk__in=group_pks)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        scope = Q()
        for operation in approved:
            group = operation.choices.group
            scope |= Q(
                vid=operation.identity.vid, **({"group__isnull": True} if group is None else {"group_id": group})
            )
        # Unscoped on purpose: a VLAN the caller cannot see still holds the VID, and the writer must not miss it.
        vlans = {}
        for vlan in VLAN.objects.select_for_update().filter(scope).order_by("pk"):
            vlans.setdefault(vlan.vid, []).append(vlan)
        # The subject, the source rows and the name rules are read after the locks, so a change made while this waited
        # counts: the name rules apply by the manufacturer of the device's current type.
        subject = self.visible_queryset(Device).select_related("device_type__manufacturer").filter(pk=obj.pk).first()
        # The snapshot must still belong to the subject's current mapping, so it is read through the fresh subject.
        snapshot = source_cache.read(subject, Resource.VLANS, self._post_server_key) if subject is not None else None
        source_by_vid = {} if snapshot is None else index_vlan_source_rows(snapshot.value(Resource.VLANS, "vlans"))[0]
        source_name = vlan_source_namer(subject) if subject is not None else None
        in_scope = self.get_vlan_groups_for_device(subject, user=self.request.user) if subject is not None else []
        ranks = group_ranks([group for group in in_scope if group.pk in locked_groups], subject)
        pairs = []
        for operation in approved:
            vid = operation.identity.vid
            source_row = source_by_vid.get(vid)
            if subject is None:
                rebuilt = intent.Unavailable("subject.available")
            elif snapshot is None:
                rebuilt = intent.Unavailable("source.available")
            elif source_row is None:
                rebuilt = intent.Unavailable("source.row")
            else:
                resolution = resolve_vlan(vid, scope_choice(operation.choices.group), ranks, vlans)
                rebuilt = build_operation(vid=vid, name=source_name(source_row, vid), resolution=resolution)
            pairs.append((operation, rebuilt))
        # The verification orders each group by its claims: a rename frees a name before another member takes it.
        return pairs

    @staticmethod
    def _report_stale(result, outcome):
        """Report one refused group by its VIDs and changed facts, or one refused token."""
        if not result.members:
            outcome.errors.append(_INVALID_CONFIRMATION)
            outcome.confirmation_error_count += 1
            return
        names = ", ".join(dict.fromkeys(f"VLAN {operation.identity.vid}" for operation in result.members))
        # A group is refused as a whole, so the text says of no single row that it changed.
        outcome.errors.append(
            f"{names}: not synced, because what you confirmed together is no longer current "
            f"({', '.join(result.paths)}). Refresh the VLAN data and try again."
        )
        outcome.confirmation_error_count += len(result.members)

    @staticmethod
    def _valid_name(operation, outcome):
        """Return whether the proposed name passes the NetBox model field, and report it when not."""
        try:
            VLAN._meta.get_field("name").clean(operation.effects.name, None)
        except ValidationError:
            outcome.errors.append(f"VLAN {operation.identity.vid}: the LibreNMS name is invalid; skipped.")
            outcome.invalid_name_count += 1
            return False
        return True

    @staticmethod
    def _report_name_conflict(*, vid, group, name, outcome):
        """Report a write that the group's unique VLAN name, or a concurrent writer, refused."""
        # NetBox keeps VLAN names unique in a group, and a VLAN name rule can make two VIDs share a name.
        if VLAN.objects.filter(group_id=group, name=name).exists():
            outcome.errors.append(f'VLAN {vid}: the VLAN group already has a VLAN named "{name}"; skipped.')
            outcome.name_taken_count += 1
        else:
            outcome.errors.append(f"VLAN {vid}: the VLAN could not be written after a concurrent change; skipped.")
            outcome.concurrent_change_count += 1

    def _create(self, request, operation, outcome):
        """Create the VLAN of one verified create operation under the caller's add constraints."""
        effects = operation.effects
        if not self._valid_name(operation, outcome):
            return False
        try:
            with row_savepoint():
                vlan = VLAN.objects.create(
                    vid=effects.vid, group_id=effects.group, name=effects.name, status=effects.status
                )
                if not saved_in_scope(vlan, request.user, "add"):
                    raise PermissionsViolation()
        except PermissionsViolation:
            outcome.errors.append(
                f"VLAN {effects.vid}: the new VLAN is outside your add permission constraints; skipped."
            )
            outcome.add_permission_skipped_count += 1
        except IntegrityError:
            self._report_name_conflict(vid=effects.vid, group=effects.group, name=effects.name, outcome=outcome)
        else:
            outcome.created_count += 1
            return True
        return False

    @staticmethod
    def _changeable_target(operation, changeable_vlans, outcome):
        """Return the verified target VLAN when it is in the caller's change scope, and report it when not."""
        vlan = changeable_vlans.select_related("group").filter(pk=operation.effects.vlan).first()
        if vlan is None:
            outcome.errors.append(
                f"VLAN {operation.identity.vid}: an existing VLAN in this scope is outside your change permission; "
                "skipped."
            )
            outcome.permission_skipped_count += 1
        return vlan

    def _rename(self, request, operation, changeable_vlans, outcome):
        """Apply one verified, confirmed rename to its target VLAN, which the rebuild locked."""
        vlan = self._changeable_target(operation, changeable_vlans, outcome)
        if vlan is None or not self._valid_name(operation, outcome):
            return False
        vlan.snapshot()
        vlan.name = operation.effects.name
        try:
            with row_savepoint():
                vlan.save(update_fields=["name", "last_updated"])
                if not saved_in_scope(vlan, request.user, "change"):
                    raise PermissionsViolation()
        except PermissionsViolation:
            outcome.errors.append(
                f"VLAN {operation.identity.vid}: the renamed VLAN is outside your change permission; skipped."
            )
            outcome.permission_skipped_count += 1
        except IntegrityError:
            self._report_name_conflict(
                vid=operation.identity.vid, group=vlan.group_id, name=operation.effects.name, outcome=outcome
            )
        else:
            outcome.updated_count += 1
            return True
        return False

    def _write(self, request, operation, changeable_vlans, outcome):
        """Write one verified operation and return whether it holds: written, or unchanged."""
        if isinstance(operation, VLANCreate):
            return self._create(request, operation, outcome)
        if not operation.renames:
            outcome.skipped_count += 1
            return True
        return self._rename(request, operation, changeable_vlans, outcome)

    def _disclose(self, members, changeable_vlans, outcome):
        """Disclose every write of a dependency group that holds an unconfirmed rename; write nothing."""
        entries = []
        for member in members:
            operation = member.operation
            if isinstance(operation, VLANUpdate) and not operation.renames:
                outcome.skipped_count += 1
                continue
            if isinstance(operation, VLANUpdate):
                vlan = self._changeable_target(operation, changeable_vlans, outcome)
                if vlan is None:
                    # A rename outside the change scope can never apply, so its group is not offered either.
                    return
                group, current_name = vlan.group, operation.assumptions.target.name
            else:
                group = self.restricted_queryset(VLANGroup).filter(pk=operation.choices.group).first()
                current_name = None
            entries.append(
                {
                    "vid": operation.identity.vid,
                    "group": str(group) if group is not None else "Global",
                    "current_name": current_name,
                    "proposed_name": operation.effects.name,
                    # The disclosure passes on the token of the verified operation; it never mints one.
                    "token": member.token,
                }
            )
        outcome.conflicts.extend(entries)

    def _apply_group(self, request, members, *, confirm, changeable_vlans, outcome):
        """Write one verified dependency group in one savepoint, in the rebuild's schedule, or disclose it."""
        if not confirm and any(isinstance(m.operation, VLANUpdate) and m.operation.renames for m in members):
            self._disclose(members, changeable_vlans, outcome)
            return
        group = _VLANSyncOutcome()
        held = []
        try:
            with row_savepoint():
                held = [m for m in members if self._write(request, m.operation, changeable_vlans, group)]
                if len(held) != len(members):
                    raise _GroupRolledBack()
                group.written = {VLAN_DRAFT.operation_key(member.operation) for member in members}
        except _GroupRolledBack:
            outcome.absorb(group, written=False)
            for member in held:
                outcome.errors.append(
                    f"VLAN {member.operation.identity.vid}: not written, because another change of its group failed."
                )
                outcome.rolled_back_count += 1
        else:
            outcome.absorb(group, written=True)

    @staticmethod
    def _report_outcome(request, outcome):
        """Add one batch summary message without claiming rejected rows as successes."""
        parts = outcome.success_parts()
        skip_reasons = outcome.skip_reasons()
        if parts:
            messages.success(request, f"VLANs synced: {', '.join(parts + skip_reasons)}.")
        elif skip_reasons:
            messages.warning(request, f"No VLANs synced: {', '.join(skip_reasons)}.")
        elif not outcome.conflicts:
            messages.warning(request, "No VLANs were created or updated.")

    def _review(self, request, obj, object_type):
        """
        Assess the ticked rows with their posted scope choices and show the resulting operations.

        This is the first step of a page without JavaScript. It writes nothing; an explicit apply of the
        offered tokens follows in another request.
        """
        vids, invalid = self._reviewed_vids(request)
        if invalid:
            messages.error(request, "A selected VLAN has no usable VID; nothing to review.")
        snapshot = source_cache.read(obj, Resource.VLANS, self._post_server_key)
        if snapshot is None:
            messages.error(request, "No cached VLAN data. Please refresh VLANs first.")
            return self._tab_answer(obj)
        choices = {}
        for vid in vids:
            choice = request.POST.get(f"vlan_group_{vid}")
            try:
                choice_group(choice)
            except ValueError:
                messages.error(request, f"VLAN {vid}: the VLAN group selection is missing; nothing to review.")
            else:
                choices[str(vid)] = choice
        groups, vlans = self.vlan_scope(request, obj)
        rows = self.vlan_rows(request, obj, self._post_server_key, snapshot, choices, (groups, vlans))
        rows = {row["row_key"]: row for row in rows if row["row_key"] in choices}
        entries = []
        for key in choices:
            row = rows.get(key)
            if row is None or row["operation"] is None:
                messages.error(
                    request, f"VLAN {key}: the VLAN data offers no change for this choice; nothing to review."
                )
                continue
            operation = row["operation"]
            if isinstance(operation, VLANUpdate) and not operation.renames:
                messages.info(request, f"VLAN {key}: unchanged.")
                continue
            group = next((group for group in groups if group.pk == operation.choices.group), None)
            entries.append(
                {
                    "vid": operation.identity.vid,
                    "group": str(group) if group is not None else "Global",
                    "current_name": operation.assumptions.target.name if isinstance(operation, VLANUpdate) else None,
                    "proposed_name": operation.effects.name,
                    "token": row["evidence_token"],
                }
            )
        if not entries:
            return self._tab_answer(obj)
        return self._render_conflicts(request, entries, obj, object_type, review=True)

    def _handle_create_vlans(self, request, obj, object_type):
        """
        Apply the operations that the user approved on the tab or in a dialog, and disclose unconfirmed renames.

        A bulk submit claims the draft, applies the token of each selected row that still signs what the row
        offers, and puts back every row that it did not write.

        Args:
            request (HttpRequest): The request that contains the selected VLAN data.
            obj (Device): The device that owns the synchronization request.
            object_type (str): The type of the target object.

        Returns:
            HttpResponse: A confirmation disclosure or the answer of the tab.

        """
        # A review reassesses only; one request never reassesses and applies.
        if request.POST.get("review_choices"):
            return self._review(request, obj, object_type)
        tokens = [token for token in request.POST.getlist(intent.FIELD) if token]
        if not tokens and request.POST.get("confirm_conflicts") == "1":
            return self.nothing_checked_answer(request, self.get_vlan_tab_url(obj))
        if not tokens and "draft_id" not in request.POST:
            # Without JavaScript the page names no draft, so a selection must go through the review step.
            if any(request.POST.getlist("select")) or request.POST.get("sync_one"):
                messages.error(
                    request, "The selected VLAN rows carry no confirmation. Select the rows, then use Review choices."
                )
            else:
                messages.error(request, "No VLAN changes selected.")
            return self._tab_answer(obj)

        # The rebuild reads the snapshot again under its locks; this read gives the draft and the row check their rows.
        snapshot = source_cache.read(obj, Resource.VLANS, self._post_server_key)
        if snapshot is None:
            messages.error(request, "No cached VLAN data. Please refresh VLANs first.")
            return self._tab_answer(obj)

        draft = VLAN_DRAFT.find(request, obj, self._post_server_key, snapshot)
        claim = disclosure = None
        if not tokens and (sync_one := request.POST.get("sync_one")) is not None:
            tokens = self._displayed_row(request, obj, snapshot, draft, sync_one)
            if not tokens:
                messages.error(request, ROW_CHANGED)
                return self._tab_answer(obj)
        elif not tokens:
            try:
                claim, disclosure = self.claim(request, draft)
            except DraftConflict:
                messages.error(request, SELECTION_CHANGED)
                return self._tab_answer(obj)
        return self._apply(request, obj, object_type, snapshot, draft, tokens, claim, disclosure)

    def _apply(self, request, obj, object_type, snapshot, draft, tokens, claim, disclosure):
        """Apply *tokens*, or the claimed selection, settle the draft, and answer with the outcome."""
        outcome = _VLANSyncOutcome()
        approval = None
        try:
            if claim is not None:
                tokens, approval, refusal = self._claimed_tokens(request, obj, snapshot, draft, claim, disclosure)
                if refusal is not None:
                    return refusal
            self._apply_tokens(request, obj, tokens, outcome)
        except Exception:
            # A failure before the commit wrote nothing; a commit callback that fails after it leaves the rows written.
            self.settle(request, draft, claim, outcome.written if outcome.committed else frozenset())
            if outcome.committed:
                self._schedule_cache_mutation(request, obj, outcome)
            raise
        # A row that wrote nothing and a disclosed rename stay in the draft for the next submit.
        consumed = outcome.written | (approval.withdrawn if approval is not None else frozenset())
        self.settle(request, draft, claim, consumed)
        self.report_refusals(request, approval)

        for error in outcome.errors:
            messages.error(request, error)
        self._report_outcome(request, outcome)

        self._schedule_cache_mutation(request, obj, outcome)
        if outcome.conflicts:
            response = self._render_conflicts(request, outcome.conflicts, obj, object_type)
            if claim is not None and request.htmx:
                # The claim changed the draft, so the tab behind the dialog reads its results again.
                response["HX-Trigger"] = json.dumps({RESULTS_STALE_EVENT: None})
                self.name_revision(response, draft)
            return apply_request_cache_transition(request, response)
        return apply_request_cache_transition(request, self._tab_answer(obj, draft))

    def _schedule_cache_mutation(self, request, obj, outcome):
        """Publish the change that the committed writes made to the VLANs tab and its dependent tabs."""
        if outcome.created_count or outcome.updated_count:
            schedule_request_cache_mutation(
                request,
                obj,
                SyncTab.VLANS,
                self._post_server_key,
                source_fragment_required=bool(outcome.conflicts),
            )

    def _apply_tokens(self, request, obj, tokens, outcome):
        """Verify *tokens* under the writer's locks and apply each verified dependency group, or disclose it."""
        context = intent.IntentContext(request.user.pk, (obj._meta.label_lower, obj.pk), self._post_server_key)
        confirm = request.POST.get("confirm_conflicts") == "1"
        changeable_vlans = self.restricted_queryset(VLAN, "change")
        with atomic_with_events():
            # Registered first, so it runs before a commit callback that can fail.
            transaction.on_commit(outcome.note_commit)
            verification = intent.verify(
                tokens,
                policy=VLAN_DRAFT.policy,
                context=context,
                rebuild=partial(self._rebuild, obj=obj),
            )
            for result in verification.results:
                if isinstance(result, intent.Stale):
                    self._report_stale(result, outcome)
                else:
                    self._apply_group(
                        request, result.members, confirm=confirm, changeable_vlans=changeable_vlans, outcome=outcome
                    )

    def _displayed_row(self, request, obj, snapshot, draft, raw_vid):
        """
        Return the token of a row action whose page shows the row as it is now, in a list; else an empty list.

        The action posts the draft ID and revision of its page and the row's token. Another draft or
        revision, or a token that does not sign the operation that the row offers now, applies nothing.
        """
        shown = (str(request.POST.get("draft_id")), self.posted_revision(request))
        if draft is None or shown != (draft.draft_id, draft.revision):
            return []
        token = request.POST.get("evidence") or ""
        offered = self._offered(request, obj, snapshot, draft.entries())
        verification = VLAN_DRAFT.verify_tokens(request, obj, self._post_server_key, [token], offered)
        return [token] if set(verification.approved) == {str(normalize_vlan_vid(raw_vid))} else []

    def _offered(self, request, obj, snapshot, entries):
        """Return the operation that each row of the tab offers with the draft *entries* (see ``DraftTab.offered``)."""
        scope = self.vlan_scope(request, obj)
        rows = self.vlan_rows(request, obj, self._post_server_key, snapshot, chosen_scopes(entries), scope)
        return VLAN_DRAFT.offered(rows)

    def _claimed_tokens(self, request, obj, snapshot, draft, claim, disclosure):
        """
        Return the token of each claimed selected row that still signs what the row offers.

        Returns:
            tuple[list, ApprovedRows | None, HttpResponse | None]: The tokens, what the submit does with each selected
                row, and the refusal of the whole submit, which settled the claim.

        """
        selected = {key: entry.evidence for key, entry in claim.entries.items() if entry.intent is Intent.ON}
        offered = self._offered(request, obj, snapshot, claim.entries)
        verification = VLAN_DRAFT.verify_tokens(request, obj, self._post_server_key, selected.values(), offered)
        if not disclosure.covers(claim.entries, verification.approved):
            return [], None, self.undisclosed(draft, claim)
        tokens = [token for key, token in selected.items() if key in verification.approved]
        self.required_object_permissions = {"POST": self._required_post_permissions(request, tokens)}
        if error := self.require_all_permissions("POST"):
            draft.restore(claim, claim.entries)
            return [], None, error
        approval = self.approved_rows(request, obj, self._post_server_key, claim.entries, offered, verification)
        if tokens:
            return tokens, approval, None
        self.settle(request, draft, claim, approval.withdrawn)
        self.report_refusals(request, approval)
        if not selected:
            messages.error(request, "No VLAN changes selected.")
        return [], approval, self._tab_answer(obj, draft)
