import json
import logging
from copy import deepcopy
from dataclasses import dataclass, field

from collections import Counter

import netaddr

from dcim.models import Device, Interface, VirtualChassis
from django.contrib import messages
from django.core import signing
from django.core.exceptions import BadRequest, ValidationError
from django.db import IntegrityError
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View
from ipam.models import VRF, IPAddress
from utilities.exceptions import PermissionsViolation
from virtualization.models import VirtualMachine, VMInterface

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.ip_addresses import address_ids_text, ip_assignment_ports, vrf_address_ids
from netbox_librenms_plugin.constants import OOB_INVENTORY_SOURCE
from netbox_librenms_plugin.interface_rules import PortSyncBlocked, interface_rules_for_request
from netbox_librenms_plugin.interface_sync import (
    require_interfaces_in_scope,
    resolve_or_create_interface_from_port,
)
from netbox_librenms_plugin.ip_addressing import parse_address_with_prefix
from netbox_librenms_plugin.ip_rules import ip_rules_for_request
from netbox_librenms_plugin.librenms_ids import normalize_librenms_port_id
from netbox_librenms_plugin.selection_draft import DraftConflict, Intent
from netbox_librenms_plugin.server_mappings import name_match_may_be_port, prefetch_mappings, read_mapping
from netbox_librenms_plugin.sync_cache import (
    SyncTab,
    apply_request_cache_transition,
    render_sync_cache_miss,
    schedule_request_cache_mutation,
)
from netbox_librenms_plugin.sync_query import page_query_url
from netbox_librenms_plugin.sync_rows import (
    IP_DRAFT,
    RESULTS_STALE_EVENT,
    REVISION_HEADER,
    ip_rows,
    read_ip_assessment,
    verified_operations,
)
from netbox_librenms_plugin.sync_view_scope import (
    DISPLAY_ACTIONS,
    VRF_UNAVAILABLE,
    WITHHELD,
    SyncViewScope,
    VisibleInterface,
    address_key,
    visible_to,
)
from netbox_librenms_plugin.transactions import (
    atomic_with_events,
    CommittedFollowUpError,
    classify_conflict,
    row_savepoint,
    run_transaction,
    saved_in_scope,
    update_existing_row,
)
from netbox_librenms_plugin.utils import (
    acquire_advisory_transaction_lock,
    build_migrated_context,
    index_ip_sync_rows,
    index_ip_port_records,
    ip_row_port_record,
    normalize_ip_sync_row_id,
    PortDisclosure,
    resolve_create_missing_interfaces,
    resolve_interface_row_device,
    resolve_set_primary_ip,
    same_host,
    syncable_interface_name,
    exception_text_for,
)
from netbox_librenms_plugin.views.object_sync.devices import DeviceLibreNMSSyncView
from netbox_librenms_plugin.views.object_sync.vms import VMLibreNMSSyncView
from netbox_librenms_plugin.views.mixins import (
    CacheMixin,
    LibreNMSAPIMixin,
    LibreNMSPermissionMixin,
    NetBoxObjectPermissionMixin,
)

logger = logging.getLogger(__name__)

IP_CONFLICT_SIGNING_SALT = "netbox_librenms_plugin.ip_address_conflict"

# One refusal for every row that an object outside the view scope blocks; it names no object.
VIEW_SCOPE_REFUSAL = "The address or its interface is outside your view scope. Refresh the IP data and try again."
STALE_MEMBERSHIP_REFUSAL = "The chassis members changed. Refresh the IP data and try again."
STALE_INTERFACE_REFUSAL = (
    "The matched NetBox interface is now bound to a different LibreNMS port. Refresh the IP data and try again."
)

# The submit names another draft or revision than the user's draft has now.
SELECTION_CHANGED = (
    "The selection changed in another window, or the IP data was refreshed. Review the tab and sync again."
)
# The page of the submit did not show each row that the submit would write.
UNDISCLOSED_SELECTION = "The tab did not show every selected row, so nothing was synced. Review the tab and sync again."
# Selected rows whose evidence is not the evidence that the user approved; they are put back to select again.
CHANGED_ROWS = "These IP addresses changed after you selected them, so they were not synced. Select them again: {}."
# A selected row whose confirmation no longer matches the row; the paths name the changed facts.
STALE_ROW = "IP address {}: it changed after you selected it ({}), so it was not synced. Select the row again."
# A row action of a page that does not show the row as it is now.
ROW_CHANGED = "The IP address changed after the page showed it, so it was not synced. Review the row and sync it again."


def _posted_revision(request):
    """Return the draft revision that the page names, or None when it names none."""
    try:
        return int(request.POST.get("expected_revision"))
    except (TypeError, ValueError):
        return None


def _ip_host_lock_identity(parsed, vrf) -> str:
    """Return the advisory-lock identity for one canonical host and VRF."""
    vrf_identity = vrf.pk if vrf is not None else 0
    return f"netbox-librenms-plugin:ip-host:{parsed.ip}:vrf:{vrf_identity}"


def _acquire_ip_host_lock(parsed, vrf) -> None:
    """Serialize writes for one canonical host and VRF."""
    acquire_advisory_transaction_lock(_ip_host_lock_identity(parsed, vrf))


def vrf_create_lock_identity(name):
    """Return the advisory lock identity that serializes creating a VRF with *name*."""
    return f"netbox-librenms-plugin:vrf-create:{name}"


@dataclass
class _WrittenRows:
    """The pks of the interfaces and the addresses that the rows of one IP sync wrote."""

    interface_ids: set = field(default_factory=set)
    created_interface_ids: set = field(default_factory=set)
    # By the action that wrote the address.
    address_ids: dict = field(default_factory=lambda: {"add": set(), "change": set()})


class _PrimaryIPNotEligible(Exception):
    """NetBox would refuse the matched interface as the owner's primary IP interface."""


class _ApprovedRowChanged(Exception):
    """Under the row's locks, a fact of the row is not the one that the user approved; ``path`` names the fact."""

    def __init__(self, path):
        super().__init__(path)
        self.path = path


def _primary_ip_interface_is_eligible(owner, interface):
    """
    Return whether NetBox accepts an address on *interface* as the primary IP of *owner*.

    ``_build_interface_maps`` indexes ALL VC member interfaces, so *interface* can belong to a
    sibling member. NetBox's ``Device.clean()`` accepts a primary IP on any same-VC member's
    non-mgmt-only interface (``vc_interfaces(if_master=False)``), so only an interface outside the
    owner's VC, or a sibling's mgmt-only interface, is refused.
    """
    return not (
        isinstance(owner, Device)
        and isinstance(interface, Interface)
        and interface.device_id != owner.pk
        and not (
            owner.virtual_chassis_id is not None
            and interface.device is not None
            and interface.device.virtual_chassis_id == owner.virtual_chassis_id
            and not interface.mgmt_only
        )
    )


class SyncIPAddressesView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, LibreNMSAPIMixin, CacheMixin, View):
    """Synchronize IP addresses from LibreNMS cache into NetBox."""

    required_object_permissions = {
        "POST": [
            ("add", IPAddress),
            ("change", IPAddress),
        ],
    }

    @staticmethod
    def _create_missing_interfaces(request):
        """Return true when this request may materialize missing interfaces."""
        return resolve_create_missing_interfaces(request)

    def _required_permissions(self, object_type):
        """
        Return the POST permissions, narrowed to the owner model this request targets.

        One view serves both Devices and VirtualMachines, so the permissions cannot be declared statically. The
        interfaces and the VRF of each row resolve through the display scope (view or change), so no gate asks for them.

        Args:
            object_type (str): ``"device"`` or ``"virtualmachine"`` from the URL.

        Returns:
            dict: The ``required_object_permissions`` mapping for this request.

        """
        if object_type == "device":
            owner_model = Device
            interface_model = Interface
        elif object_type == "virtualmachine":
            owner_model = VirtualMachine
            interface_model = VMInterface
        else:
            raise Http404("Invalid object type.")

        perms = [
            ("view", owner_model),
            *type(self).required_object_permissions["POST"],
        ]
        if resolve_set_primary_ip(self.request):
            perms.append(("change", owner_model))
        if self._create_missing_interfaces(self.request):
            perms.extend((("add", interface_model), ("change", interface_model)))
        return {"POST": perms}

    @staticmethod
    def _scoped_vrf(scope, vrf_id):
        """Return the VRF *vrf_id* names through the view scope, or None for Global; any other id refuses the row."""
        try:
            return scope.vrf(vrf_id)
        except (BadRequest, Http404):
            raise ValueError(VRF_UNAVAILABLE) from None

    def assess_cached_snapshot(self, obj):
        """Return the stored IP snapshot assessed for the request user, or None when none is stored."""
        snapshot = source_cache.read(obj, Resource.IP_ADDRESSES, self._post_server_key)
        if snapshot is None:
            return None
        return read_ip_assessment(self.request, obj, snapshot, self._post_server_key)

    @staticmethod
    def _owner_action(request):
        """Return the action the sync needs on the owner: ``change`` when it sets the Primary IP, else ``view``."""
        return "change" if resolve_set_primary_ip(request) else "view"

    def get_object(self, object_type, pk, action="view"):
        """Return the Device or VirtualMachine that the user may change, or for the action ``view`` may see."""
        model = {"device": Device, "virtualmachine": VirtualMachine}.get(object_type)
        if model is None:
            raise Http404("Invalid object type.")
        if action == "view":
            return self.visible_object_or_404(model, pk=pk)
        return self.restrict_object_or_404(model, action, pk=pk)

    def get_ip_tab_url(self, obj):
        """Return the URL for the IP addresses sync tab, with the page query the request carries."""
        if isinstance(obj, Device):
            url_name = "plugins:netbox_librenms_plugin:device_librenms_sync"
        else:
            url_name = "plugins:netbox_librenms_plugin:vm_librenms_sync"
        # Resolve the server_key to scope the redirect back to a working tab. Prefer the
        # POST-resolved key; without it (the failed-rebind path, which redirects before
        # _post_server_key is assigned) read the librenms_api property, which reuses an already
        # bound client and otherwise builds the active/default one. Swallow a construction failure
        # (a misconfigured default) so we still redirect gracefully instead of raising. The
        # redirect must carry the resolved server_key (see test_unknown_server_key_errors_without_500).
        server_key = getattr(self, "_post_server_key", None)
        if not server_key:
            try:
                server_key = self.librenms_api.server_key
            except Exception:  # a redirect helper must degrade, never 500 (misconfigured default)
                server_key = None
        # The action URL carries the page query, so the tab comes back with every tab's filters and page.
        return page_query_url(
            self.request, reverse(url_name, args=[obj.pk]), {"tab": "ipaddresses", "server_key": server_key}
        )

    @staticmethod
    def _is_confirmation(request):
        """Return whether the request posts the confirmation dialog, also with no change checked."""
        return any(request.POST.get(name) for name in ("force_all", "force_selected", "force_conflict"))

    @staticmethod
    def _restore_unwritten(draft, claim, written):
        """Put back the claimed rows that the submit did not write; a written row keeps only its choices."""
        written = written & claim.entries.keys()
        draft.restore(claim, claim.entries.keys() - written, consumed=written)

    @staticmethod
    def _release_written(request, draft, written):
        """Take the selection of the rows that a row action or a confirmation wrote, and return the draft."""
        if draft is not None:
            draft.release(_posted_revision(request), written)
        return draft

    def tab_answer(self, request, obj, draft=None):
        """
        Answer an action of the IP tab: the messages, and the event that makes the page read the tab again.

        The answer names no URL: the page reads its current destination through its navigation scheduler,
        so a late answer never takes the browser back over a newer navigation. After a change of *draft*,
        ``X-Draft-Revision`` names the revision that the submit left, which the page's draft
        writer sends with the input made during the submit; without one after a claim (another window
        changed the draft meanwhile) the page's draft is stale. A plain POST is redirected to the tab.
        """
        if not request.htmx:
            return redirect(self.get_ip_tab_url(obj))
        response = render(request, "inc/messages.html")
        # Only the out-of-band messages swap; the target of the posting form stays as it is.
        response["HX-Reswap"] = "none"
        trigger = {RESULTS_STALE_EVENT: None}
        if self._is_confirmation(request):
            # A confirmation posts from the dialog, which its answer closes.
            trigger["closeModal"] = None
        response["HX-Trigger"] = json.dumps(trigger)
        if draft is not None and not draft.changed_since_claim:
            response[REVISION_HEADER] = str(draft.revision)
        return response

    def post(self, request, object_type, pk):  # noqa: C901
        """
        Sync IP rows from the stored LibreNMS snapshot into NetBox.

        A bulk submit takes the selected rows of the user's draft (a claim) and puts back every row it
        did not write. ``sync_one`` syncs one row with the VRF the draft shows for it. ``force_all`` and
        ``force_selected`` (with ``force_conflict``) sync the rows of their signed confirmations. These two
        take only the rows that they wrote out of the draft.
        """
        # Check both plugin write and NetBox object permissions (owner read included).
        self.required_object_permissions = self._required_permissions(object_type)
        if error := self.require_all_permissions("POST"):
            return error

        obj = self.get_object(object_type, pk, self._owner_action(request))

        # The POSTed server scopes the snapshot. A stale or tampered request can carry an
        # unknown key, so answer with a user-facing error instead of a 500.
        post_server_key = self.rebind_api_for_posted_server(request.POST)
        if post_server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self.tab_answer(request, obj)
        self._post_server_key = post_server_key

        # The draft, the evidence check and the writer read this one snapshot. A refresh that finds
        # no IPs still writes a valid snapshot, so only a genuine miss (None) is a cache miss.
        snapshot = source_cache.read(obj, Resource.IP_ADDRESSES, post_server_key)
        if snapshot is None:
            if response := render_sync_cache_miss(
                request,
                "IP Addresses",
                retarget="#ipaddress-sync-content",
            ):
                return response
            messages.error(request, "Cache has expired. Please refresh the IP data.")
            return self.tab_answer(request, obj)

        force_intents, intent_errors, intent_rows = self._load_force_intents(request, obj, object_type, post_server_key)
        draft = claim = approved = None
        confirming = self._is_confirmation(request)
        if confirming and not request.POST.get("force_all") and not request.POST.getlist("force_conflict"):
            messages.error(request, "No change is checked. Check each change that you want to confirm.")
            if not request.htmx:
                return redirect(self.get_ip_tab_url(obj))
            response = render(request, "inc/messages.html")
            # The dialog stays open, so the user can check a change.
            response["HX-Reswap"] = "none"
            return response
        if not confirming:
            # A conflict intent applies only with its confirmation; a plain submit or a row action writes none.
            force_intents = {}
        if confirming:
            draft = IP_DRAFT.find(request, obj, post_server_key, snapshot)
            assessment = read_ip_assessment(request, obj, snapshot, post_server_key)
            selected = dict.fromkeys(self._confirmed_rows(request, force_intents))
        elif sync_one := request.POST.get("sync_one"):
            draft = IP_DRAFT.find(request, obj, post_server_key, snapshot)
            assessment, approved = self._displayed_row(request, obj, post_server_key, snapshot, sync_one, draft)
            if not approved:
                messages.error(request, ROW_CHANGED)
                return self.tab_answer(request, obj)
            selected = {row_id: operation.choices.vrf for row_id, operation in approved.items()}
        else:
            draft = IP_DRAFT.find(request, obj, post_server_key, snapshot)
            try:
                if draft is None or "draft_id" not in request.POST:
                    raise DraftConflict("A newer snapshot replaced the draft, or the page names none.")
                disclosure = IP_DRAFT.disclosure(request.POST)
                claim = draft.claim(str(request.POST.get("draft_id")), _posted_revision(request))
            except DraftConflict:
                messages.error(request, SELECTION_CHANGED)
                return self.tab_answer(request, obj)

        try:
            if claim is not None:
                assessment = ip_rows(request, obj, post_server_key, snapshot, claim.entries)
                verification = self._verified_claim(request, obj, post_server_key, claim, assessment)
                if not disclosure.covers(claim.entries, verification.approved):
                    draft.restore(claim, claim.entries)
                    return HttpResponse(UNDISCLOSED_SELECTION, status=409)
                approved = self._approved_rows(request, claim, verification)
                selected = {row_id: operation.choices.vrf for row_id, operation in approved.items()}
            if not selected:
                if claim is not None:
                    draft.restore(claim, claim.entries)
                    if not any(entry.intent is Intent.ON for entry in claim.entries.values()):
                        messages.error(request, "No IP addresses selected for synchronization.")
                    return self.tab_answer(request, obj, draft)
                if intent_errors:
                    for error in dict.fromkeys(intent_errors.values()):
                        messages.error(request, error)
                    return self.tab_answer(request, obj)
                messages.error(request, "No IP addresses selected for synchronization.")
                return self.tab_answer(request, obj)
            results = self.process_ip_sync(
                request,
                selected,
                assessment,
                obj,
                object_type,
                force_intents=force_intents,
                approved=approved,
                ambiguity_rows=self._ambiguity_rows(request, claim, intent_rows),
            )
        except CommittedFollowUpError as exc:
            if claim is not None:
                # The written rows committed and stay consumed; every other claimed row goes back.
                self._restore_unwritten(draft, claim, exc.result["written"])
            else:
                self._release_written(request, draft, exc.result["written"])
            if exc.result["mutated"]:
                # The request claims its subject, so no write signal publishes the committed change.
                self._schedule_cache_mutation(request, obj, post_server_key, exc.result)
            raise
        except Exception:
            # Every other failure after the claim wrote nothing, so the claimed rows go back as the user left them.
            if claim is not None:
                draft.restore(claim, claim.entries)
            raise
        if claim is not None:
            # A row that wrote nothing, a choice and an exclusion stay in the draft for the next submit.
            self._restore_unwritten(draft, claim, results["written"])
        else:
            draft = self._release_written(request, draft, results["written"])
        self.display_sync_results(request, results)
        for error in dict.fromkeys(intent_errors.values()):
            messages.error(request, error)

        if results["mutated"]:
            self._schedule_cache_mutation(request, obj, post_server_key, results)

        if results["conflicts"]:
            conflict_context = {
                "conflicts": results["conflicts"],
                "has_forceable_conflicts": any(conflict["forceable"] for conflict in results["conflicts"]),
                "object_type": object_type,
                "object": obj,
                "server_key": post_server_key,
                "set_primary_ip": resolve_set_primary_ip(request),
                "create_missing_interfaces": resolve_create_missing_interfaces(request),
                "cancel_url": self.get_ip_tab_url(obj),
            }
            if not request.htmx:
                conflict_context["full_page"] = True
                # NetBox marks a tab active only for the same ViewTab instance.
                conflict_context["tab"] = (
                    DeviceLibreNMSSyncView.tab if isinstance(obj, Device) else VMLibreNMSSyncView.tab
                )
                response = render(
                    request,
                    "netbox_librenms_plugin/ip_address_conflicts_page.html",
                    conflict_context,
                )
            else:
                response = render(
                    request,
                    "netbox_librenms_plugin/htmx/ip_address_conflicts.html",
                    conflict_context,
                )
                if claim is not None:
                    # The claim changed the draft, so the tab behind the dialog reads its results again.
                    response["HX-Trigger"] = json.dumps({RESULTS_STALE_EVENT: None})
                    if not draft.changed_since_claim:
                        response[REVISION_HEADER] = str(draft.revision)
            return apply_request_cache_transition(request, response)

        return apply_request_cache_transition(request, self.tab_answer(request, obj, draft))

    @staticmethod
    def _schedule_cache_mutation(request, obj, server_key, results):
        """Publish the change that the committed writes of *results* made to the IP tab and its dependent tabs."""
        schedule_request_cache_mutation(
            request, obj, SyncTab.IP_ADDRESSES, server_key, source_fragment_required=bool(results["conflicts"])
        )

    @staticmethod
    def _ambiguity_rows(request, claim, intent_rows):
        """
        Return every row that the user selected or confirmed, whether its approval or intent survived or not.

        These rows decide whether the management IP is ambiguous. A draft submit reads its claimed selection,
        Confirm all every posted intent, a confirmation its checked rows, and a row action its row.
        """
        if claim is not None:
            return [key for key, entry in claim.entries.items() if entry.intent is Intent.ON]
        if request.POST.get("force_all"):
            return list(intent_rows)
        posted = request.POST.getlist("force_conflict") or [request.POST.get("sync_one")]
        rows = {}
        for value in posted:
            try:
                # Keyed by the canonical row ID, so a value posted twice is one row.
                rows[normalize_ip_sync_row_id(value)] = None
            except (TypeError, ValueError):
                continue
        return list(rows)

    @staticmethod
    def _confirmed_rows(request, force_intents):
        """Return the row IDs of the signed confirmations that the user confirmed."""
        if request.POST.get("force_all"):
            return list(force_intents)
        # The checkbox and its signed intent post together, but an expired intent drops out of
        # force_intents while the checkbox value survives. The confirmation form carries no VRF of
        # the row, so such a row would be classified against the Global VRF instead of the one the
        # user confirmed. Keep only rows whose intent is still valid.
        confirmed = set()
        for value in request.POST.getlist("force_conflict"):
            try:
                confirmed.add(normalize_ip_sync_row_id(value))
            except ValueError:
                continue
        return [row_id for row_id in force_intents if row_id in confirmed]

    @staticmethod
    def _displayed_row(request, obj, server_key, snapshot, raw_row_id, draft):
        """
        Return the assessment and ``{row_id: operation}`` of a row action whose page shows the row as it is now.

        The action posts the draft ID and revision of its page and the row's confirmation-intent token.
        Another draft or revision, or a token that does not verify against the row's current operation,
        gives an empty dict: the action writes nothing and leaves the draft as it is.
        """
        try:
            row_id = normalize_ip_sync_row_id(raw_row_id)
        except (TypeError, ValueError):
            return None, {}
        shown = (str(request.POST.get("draft_id")), _posted_revision(request))
        if draft is None or shown != (draft.draft_id, draft.revision):
            return None, {}
        assessment = ip_rows(request, obj, server_key, snapshot, draft.entries())
        verification = verified_operations(
            request, obj, server_key, [request.POST.get("evidence") or ""], assessment.rows
        )
        return assessment, {key: operation for key, operation in verification.approved.items() if key == row_id}

    @staticmethod
    def _check_created_interface(approval, resolved):
        """
        Refuse an interface that the approval of a row without an interface did not show, under the port claim.

        Such an approval signs the member that gets the interface, and the unbound interface of that member
        that the sync takes instead of creating one. A binding of the port, another existing interface, or
        another member came after the approval.
        """
        interface = resolved.interface
        if resolved.already_bound:
            raise _ApprovedRowChanged("assumptions.interface")
        if (None if resolved.created else interface.pk) != approval.assumptions.taken_interface:
            raise _ApprovedRowChanged("assumptions.taken_interface")
        owner = interface.device if isinstance(interface, Interface) else None
        signed_owner = owner.pk if owner is not None and owner.virtual_chassis_id is not None else None
        if signed_owner != approval.assumptions.owner:
            raise _ApprovedRowChanged("assumptions.owner")

    @staticmethod
    def _verified_claim(request, obj, server_key, claim, assessment):
        """Verify the token of each claimed selected row against the row as it is now."""
        tokens = [entry.evidence for entry in claim.entries.values() if entry.intent is Intent.ON]
        return verified_operations(request, obj, server_key, tokens, assessment.rows)

    @staticmethod
    def _approved_rows(request, claim, verification):
        """
        Return the verified operation of each claimed selected row whose token still matches the row, by row ID.

        A row that changed after the user selected it, or whose selection approves no token, is refused
        with one message; the restore puts it back.
        """
        selected = {key: entry.evidence for key, entry in claim.entries.items() if entry.intent is Intent.ON}
        approved = {
            key: verification.approved[key] for key, token in selected.items() if token and key in verification.approved
        }
        named = set()
        for row_ids, paths in verification.stale:
            for row_id in row_ids:
                named.add(row_id)
                messages.warning(request, STALE_ROW.format(row_id.partition("@")[0], ", ".join(paths)))
        # A row without a token, or with one that refused before any comparison, has no changed facts to name.
        changed = [key.partition("@")[0] for key in selected if key not in approved and key not in named]
        if changed:
            messages.warning(request, CHANGED_ROWS.format(", ".join(changed)))
        return approved

    @staticmethod
    def _interface_identity(interface):
        """Return a signed-payload-safe interface identity."""
        return {"model": interface._meta.label_lower, "pk": str(interface.pk)}

    @staticmethod
    def _ip_state(ip_obj):
        """Return the mutable IP state protected by a conflict intent."""
        return {
            "address": str(ip_obj.address),
            "vrf_id": ip_obj.vrf_id,
            "assigned_object_type_id": ip_obj.assigned_object_type_id,
            "assigned_object_id": str(ip_obj.assigned_object_id) if ip_obj.assigned_object_id is not None else None,
        }

    def _load_force_intents(self, request, obj, object_type, server_key):
        """
        Validate submitted conflict intents and return them by canonical row id.

        Returns:
            tuple: The valid intents by row ID, the errors, and the row ID of every posted intent of this sync
                context at any age, also a duplicate: the rows that the user confirmed.

        """
        invalid = "IP address confirmation is invalid or has expired. Refresh the IP data and try again."
        intents = {}
        errors = {}
        named = []
        for token in request.POST.getlist("conflict_intent"):
            try:
                # Without an age limit first, so an expired intent still names the row that the user confirmed.
                payload = signing.loads(token, salt=IP_CONFLICT_SIGNING_SALT)
                row_id = normalize_ip_sync_row_id(payload["row_id"])
                if (
                    payload.get("object_type") != object_type
                    or str(payload.get("object_pk")) != str(obj.pk)
                    or payload.get("server_key") != server_key
                ):
                    raise signing.BadSignature("Conflict intent belongs to another sync context.")
                named.append(row_id)
                signing.loads(token, salt=IP_CONFLICT_SIGNING_SALT, max_age=3600)
                intents[row_id] = payload
            except (KeyError, TypeError, ValueError, signing.BadSignature, signing.SignatureExpired):
                errors["unknown"] = invalid
        # Two authentic intents for one row, at any age, confirm no single change, so neither one applies.
        for row_id, count in Counter(named).items():
            if count > 1:
                intents.pop(row_id, None)
                errors["unknown"] = invalid
        return intents, errors, list(dict.fromkeys(named))

    @staticmethod
    def _same_host(a, b):
        """Report whether two address strings refer to the same host IP."""
        return same_host(a, b)

    def _lock_interface_owner_scope(self, obj, *, attribution_ids):
        """
        Lock the current interface-owner scope in the shared chassis-first order.

        *attribution_ids* are the members that resolved the row's port before the lock. A chassis
        whose members changed since then refuses the row, because that resolution is stale.
        """
        if isinstance(obj, VirtualMachine):
            locked = self.visible_queryset(VirtualMachine).select_for_update(of=("self",)).filter(pk=obj.pk).first()
            return locked, [locked] if locked is not None else []

        virtual_chassis_id = obj.virtual_chassis_id
        owner_ids = {obj.pk}
        if virtual_chassis_id is not None:
            locked_chassis = self.relock_scoped_row(VirtualChassis, pk=virtual_chassis_id)
            if locked_chassis is None:
                return None, []
            owner_ids.update(Device.objects.filter(virtual_chassis_id=virtual_chassis_id).values_list("pk", flat=True))
        if owner_ids != set(attribution_ids):
            raise ValueError(STALE_MEMBERSHIP_REFUSAL)
        locked_by_id = {
            device.pk: device
            for device in self.visible_queryset(Device)
            .select_for_update(of=("self",))
            .filter(pk__in=owner_ids)
            .order_by("pk")
        }
        locked_obj = locked_by_id.get(obj.pk)
        if locked_obj is None or locked_obj.virtual_chassis_id != virtual_chassis_id:
            return None, []
        members = [device for device in locked_by_id.values() if device.virtual_chassis_id == virtual_chassis_id]
        return locked_obj, members

    def _build_interface_creation_state(self, obj, server_key, *, attribution_ids):
        """Lock one interface-owner scope and materialize its current interface catalog."""
        locked_obj, locked_members = self._lock_interface_owner_scope(obj, attribution_ids=attribution_ids)
        if locked_obj is None:
            raise ValueError("The interface owner is no longer available in your view scope.")

        # The port resolves over every member, so a port of a hidden member never falls back to a visible one.
        attribution_members = (
            list(Device.objects.filter(virtual_chassis_id=locked_obj.virtual_chassis_id))
            if isinstance(locked_obj, Device) and locked_obj.virtual_chassis_id is not None
            else locked_members
        )
        state = {
            "locked_obj": locked_obj,
            "locked_members": locked_members,
            "visible_member_ids": {member.pk for member in locked_members},
            "members_by_id": {member.pk: member for member in attribution_members},
            "members_by_position": (
                {member.vc_position: member for member in attribution_members if member.vc_position is not None}
                if isinstance(locked_obj, Device)
                else {}
            ),
            "interfaces_by_port_id": {},
        }
        if isinstance(locked_obj, Device):
            current_interfaces = prefetch_mappings(
                Interface.objects.filter(device_id__in=state["members_by_id"]).select_related("device")
            )
            for interface in current_interfaces:
                bound_id = read_mapping(interface).own_id(server_key)
                if bound_id is not None:
                    state["interfaces_by_port_id"].setdefault(bound_id, []).append(interface)
        return state

    def _require_written_rows_in_scope(self, written, interface_model):
        """Refuse the current row when a row that this sync wrote is now outside the scope of its write."""
        if written.interface_ids:
            require_interfaces_in_scope(
                written.interface_ids,
                written.created_interface_ids,
                self.restricted_queryset(interface_model, "add"),
                self.restricted_queryset(interface_model, "change"),
            )
        for action, pks in written.address_ids.items():
            if pks and self.restricted_queryset(IPAddress, action).filter(pk__in=pks).count() < len(pks):
                raise ValueError(f"The result would be outside your {action} scope.")

    def _create_interface_for_ip(
        self,
        obj,
        ip_data,
        cached_ports_by_id,
        interface_name_field,
        server_key,
        interface_creation_state=None,
        *,
        attribution_ids,
    ):
        """
        Resolve or create the interface of the snapshot port that owns an IP row; a later row resolves to it.

        Returns:
            tuple: ``(ResolvedInterface, interface_creation_state)``.

        """
        port = ip_row_port_record(cached_ports_by_id, ip_data.get("port_id"))
        if port is None or port.get("_source") == OOB_INVENTORY_SOURCE:
            raise ValueError("The cached LibreNMS port is missing or ambiguous. Refresh the IP data.")
        if normalize_librenms_port_id(port.get("port_id")) != normalize_librenms_port_id(ip_data.get("port_id")):
            raise ValueError("The cached LibreNMS port identity changed. Refresh the IP data.")
        interface_name = port.get(interface_name_field)
        same_name_port_ids = {
            normalize_librenms_port_id(candidate.get("port_id"))
            for candidate in cached_ports_by_id.values()
            if isinstance(candidate, dict) and candidate.get(interface_name_field) == interface_name
        }
        same_name_port_ids.discard(None)
        # The name rule lives in one helper, so this reader cannot drift from the writer that
        # created the row; ambiguity stays a separate concern. The limit is per writer model.
        name_model = Interface if isinstance(obj, Device) else VMInterface
        if syncable_interface_name(port, interface_name_field, name_model) is None or len(same_name_port_ids) != 1:
            raise ValueError("The cached LibreNMS interface name is missing or ambiguous. Refresh the IP data.")

        if interface_creation_state is None:
            interface_creation_state = self._build_interface_creation_state(
                obj, server_key, attribution_ids=attribution_ids
            )
        locked_obj = interface_creation_state["locked_obj"]
        if isinstance(locked_obj, Device):
            owner = resolve_interface_row_device(
                locked_obj,
                port,
                interface_name_field,
                interfaces_by_port_id=interface_creation_state["interfaces_by_port_id"],
                members_by_position=interface_creation_state["members_by_position"],
                members_by_id=interface_creation_state["members_by_id"],
                return_device_on_failure=False,
            )
            if owner is None or owner.pk not in interface_creation_state["visible_member_ids"]:
                raise ValueError("The LibreNMS port does not identify one viewable chassis member.")
            if read_mapping(locked_obj).migrated_to(server_key) or read_mapping(owner).migrated_to(server_key):
                raise ValueError("The interface owner is read-only because it was migrated.")
            interface_model = Interface
        else:
            owner = locked_obj
            interface_model = VMInterface

        # Raises PortSyncBlocked before any write when the rules refuse the port for this owner.
        resolved = resolve_or_create_interface_from_port(
            owner,
            port,
            rules=interface_rules_for_request(self.request),
            server_key=server_key,
            interface_name_field=interface_name_field,
            addable_queryset=self.restricted_queryset(interface_model, "add"),
            changeable_queryset=self.restricted_queryset(interface_model, "change"),
            viewable_queryset=self.visible_queryset(interface_model),
        )
        interface_creation_state["interfaces_by_port_id"].setdefault(
            normalize_librenms_port_id(port.get("port_id")), []
        ).append(resolved.interface)
        return resolved, interface_creation_state

    def _lock_target_interface(self, obj, interface, interface_creation_state=None, *, attribution_ids):
        """
        Lock and recheck the current interface owner before an IP assignment.

        Returns:
            tuple: ``(locked_interface, locked_owner)``, or ``(None, None)`` when the interface
                left the owner scope.

        """
        if interface_creation_state is None:
            locked_obj, locked_owners = self._lock_interface_owner_scope(obj, attribution_ids=attribution_ids)
        else:
            locked_obj = interface_creation_state["locked_obj"]
            locked_owners = interface_creation_state["locked_members"]
        if locked_obj is None:
            return None, None
        if isinstance(locked_obj, Device):
            if not isinstance(interface, Interface):
                return None, None
            allowed_owner_ids = {owner.pk for owner in locked_owners}
            locked_interface = (
                self.visible_queryset(Interface).select_for_update(of=("self",)).filter(pk=interface.pk).first()
            )
            if locked_interface is None or locked_interface.device_id not in allowed_owner_ids:
                return None, None
            owner = {owner.pk: owner for owner in locked_owners}[locked_interface.device_id]
            server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
            if read_mapping(locked_obj).migrated_to(server_key) or read_mapping(owner).migrated_to(server_key):
                raise ValueError("The interface owner is read-only because it was migrated.")
            return locked_interface, owner
        if not isinstance(interface, VMInterface):
            return None, None
        locked_interface = (
            self.visible_queryset(VMInterface).select_for_update(of=("self",)).filter(pk=interface.pk).first()
        )
        if locked_interface is None or locked_interface.virtual_machine_id != locked_obj.pk:
            return None, None
        return locked_interface, locked_obj

    def _set_primary_ip(self, obj, ip_obj, interface):
        """
        Point ``obj.primary_ip4``/``primary_ip6`` (by family) at *ip_obj*, on *interface*.

        The owner row is read, checked and written under its lock, from the caller's change scope.
        NetBox validates the whole owner, so an owner that NetBox refuses fails the write.

        Args:
            obj (Device | VirtualMachine): The object whose primary IP to set.
            ip_obj (IPAddress): The address to set as primary, assigned to *interface*.
            interface (Interface | VMInterface): The interface that holds *ip_obj*.

        Returns:
            bool: True if the primary IP changed, False if it was already set.

        Raises:
            _PrimaryIPNotEligible: NetBox would refuse *interface* for the owner's primary IP.
            ValueError: NetBox refuses the owner, or the write moves the owner out of the change
                scope; the text is safe for the user.

        """
        field = "primary_ip6" if ip_obj.family == 6 else "primary_ip4"
        changed = False

        def point_at_ip(owner):
            nonlocal changed
            if not _primary_ip_interface_is_eligible(owner, interface):
                raise _PrimaryIPNotEligible
            if getattr(owner, f"{field}_id") == ip_obj.pk:
                return False
            setattr(owner, field, ip_obj)
            changed = True

        try:
            update_existing_row(self.restricted_queryset(type(obj), "change").filter(pk=obj.pk), point_at_ip)
        except (ValidationError, PermissionsViolation) as exc:
            raise ValueError(f"Primary IP not set: {exception_text_for(exc, type(obj), self.request.user)}") from None
        return changed

    @staticmethod
    def _cached_ip_index(assessment):
        """Index current source evidence through the table's shared identity rules."""
        return index_ip_sync_rows(assessment.rows, assessment.ports)

    def _prelock_ip_hosts(self, scope, selected, cached_index, duplicate_cached_rows, force_intents):
        """
        Acquire every valid batch host lock in one deterministic order.

        The transaction remains open across the batch. Acquire host advisory locks before the
        first Device, virtual-chassis, VM, or interface row lock so opposite row orders cannot
        hold one host lock while waiting for a shared owner scope.

        Args:
            scope (SyncViewScope): The view scope that resolves the VRFs.
            selected (dict[str, int | None]): The VRF pk of each selected IP row identifier; None is Global.
            cached_index (dict[str, dict]): The assessed rows indexed by canonical CIDR.
            duplicate_cached_rows (set[str]): The canonical row identifiers that occur more than once.
            force_intents (dict[str, dict]): The confirmed IP changes indexed by canonical row identifier.

        Returns:
            set[str]: The acquired advisory lock identities.

        """
        lock_entries = {}
        for selected_ip, vrf_id in selected.items():
            try:
                row_id = normalize_ip_sync_row_id(selected_ip)
                if row_id in duplicate_cached_rows or row_id not in cached_index:
                    continue
                parsed = parse_address_with_prefix(cached_index[row_id]["ip_with_mask"])
                force_payload = force_intents.get(row_id)
                vrf = self._scoped_vrf(
                    scope, force_payload.get("target_vrf_id") if force_payload is not None else vrf_id
                )
            except (TypeError, ValueError):
                # The row will report its existing per-row validation error in the main loop.
                continue
            lock_identity = _ip_host_lock_identity(parsed, vrf)
            lock_entries[lock_identity] = (parsed, vrf)

        for lock_identity in sorted(lock_entries):
            parsed, vrf = lock_entries[lock_identity]
            _acquire_ip_host_lock(parsed, vrf)
        return set(lock_entries)

    @staticmethod
    def _vrf_label(vrf):
        """Return a user-facing VRF label."""
        return vrf.name if vrf is not None else "Global"

    def _conflict_intent(self, *, row_id, obj, object_type, server_key, interface, vrf, ip_obj, kind):
        """Sign the complete state required to confirm one destructive IP change."""
        payload = {
            "row_id": row_id,
            "object_type": object_type,
            "object_pk": str(obj.pk),
            "server_key": server_key,
            "target_interface": self._interface_identity(interface),
            "target_vrf_id": vrf.pk if vrf is not None else None,
            "ip_pk": str(ip_obj.pk),
            "ip_state": self._ip_state(ip_obj),
            "kind": kind,
        }
        return signing.dumps(payload, salt=IP_CONFLICT_SIGNING_SALT, compress=True)

    @classmethod
    def _viewable_rows(cls, scope, parsed, vrf):
        """
        Return the rows of the row's address in every VRF and of its host in *vrf*, as the actor may view them.

        A hidden row, a row in a hidden VRF or a row on a hidden interface or owner refuses the row
        before it is classified, signed or applied. Call it after the owner and interface locks: the
        visible rows are locked (Device before IPAddress) and read again, so a change that another
        transaction committed while this row waited for a lock counts.

        Returns:
            tuple[tuple, tuple]: The rows of the address in every VRF, and the rows of the host in *vrf*.

        """
        address_rows, host_rows = cls._read_viewable_rows(scope, parsed, vrf)
        visible_pks = {ip.pk for ip in (*address_rows, *host_rows)}
        if visible_pks:
            list(
                visible_to(IPAddress.objects.all(), scope.actor)
                .select_for_update(of=("self",))
                .filter(pk__in=visible_pks)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            address_rows, host_rows = cls._read_viewable_rows(scope, parsed, vrf)
        return address_rows, host_rows

    @classmethod
    def _read_viewable_rows(cls, scope, parsed, vrf):
        """Return the rows of :meth:`_viewable_rows` without a lock, or refuse a blocked row or a hidden VRF."""
        if vrf is not None:
            # Read again: another transaction can hide the VRF while the row waits for a lock.
            cls._scoped_vrf(scope, vrf.pk)
        key = address_key(parsed)
        address = scope.address_states([key])[key]
        host = scope.host_conflicts(parsed.ip, vrf)
        if address.blocked or host.blocked:
            raise ValueError(VIEW_SCOPE_REFUSAL)
        return address.visible, host.visible

    @staticmethod
    def _require_saved_in_scope(ip_obj, user, *actions):
        """Refuse the row when the written address is outside the *actions* or the view scope of *user*."""
        for scope_action in actions:
            if not saved_in_scope(ip_obj, user, scope_action):
                raise ValueError(f"The result would be outside your {scope_action} scope.")
        if not any(saved_in_scope(ip_obj, user, action) for action in DISPLAY_ACTIONS):
            raise ValueError("The result would be outside your view scope.")

    def _build_conflict(
        self,
        *,
        row_id,
        obj,
        object_type,
        server_key,
        interface,
        vrf,
        reason,
        ip_obj=None,
        kind=None,
    ):
        """Return one user-facing conflict and its signed force intent when safe."""
        conflict = {
            "row_id": row_id,
            "address": row_id.partition("@")[0],
            "target_interface": str(interface),
            "target_vrf": self._vrf_label(vrf),
            "reason": reason,
            "forceable": ip_obj is not None and kind is not None,
            "intent": "",
        }
        if conflict["forceable"]:
            conflict["intent"] = self._conflict_intent(
                row_id=row_id,
                obj=obj,
                object_type=object_type,
                server_key=server_key,
                interface=interface,
                vrf=vrf,
                ip_obj=ip_obj,
                kind=kind,
            )
        return conflict

    def _classify_ip_change(
        self, *, viewable_rows, row_id, parsed, ip_data, obj, object_type, server_key, interface, vrf
    ):
        """
        Classify a current VRF-scoped IP state from *viewable_rows* (see :meth:`_viewable_rows`).

        Only a create writes, and the caller reads the created row back.
        """
        exact_rows_across_vrfs, target_rows = viewable_rows
        exact_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) == parsed]
        other_prefix_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) != parsed]

        if other_prefix_rows:
            if len(other_prefix_rows) == 1 and not exact_rows:
                existing_ip = other_prefix_rows[0]
                if not self.restricted_queryset(IPAddress, "change").filter(pk=existing_ip.pk).exists():
                    return (
                        None,
                        None,
                        self._build_conflict(
                            row_id=row_id,
                            obj=obj,
                            object_type=object_type,
                            server_key=server_key,
                            interface=interface,
                            vrf=vrf,
                            reason="The existing IP address is outside your change scope.",
                        ),
                    )
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason=(
                            f"Change the existing IP address from {existing_ip.address} to {parsed} "
                            "because it has a different prefix length, and assign it to the selected interface."
                        ),
                        ip_obj=existing_ip,
                        kind="change_prefix",
                    ),
                )
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason="The destination VRF already contains this host with a different prefix length.",
                ),
            )
        if len(exact_rows) > 1:
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason="The destination VRF contains duplicate matching IP addresses.",
                ),
            )
        if exact_rows:
            existing_ip = exact_rows[0]
            if existing_ip.assigned_object == interface:
                return existing_ip, "unchanged", None
            if not self.restricted_queryset(IPAddress, "change").filter(pk=existing_ip.pk).exists():
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason="The existing IP address is outside your change scope.",
                    ),
                )
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason="Reassign the existing IP address to the selected interface.",
                    ip_obj=existing_ip,
                    kind="reassign",
                ),
            )

        source_pk = ip_data.get("netbox_ip_id")
        if source_pk is not None:
            source_ip = next((row for row in exact_rows_across_vrfs if str(row.pk) == str(source_pk)), None)
            if source_ip is None:
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason="The previously matched IP address changed. Refresh the IP data.",
                    ),
                )
            if not self.restricted_queryset(IPAddress, "change").filter(pk=source_ip.pk).exists():
                return (
                    None,
                    None,
                    self._build_conflict(
                        row_id=row_id,
                        obj=obj,
                        object_type=object_type,
                        server_key=server_key,
                        interface=interface,
                        vrf=vrf,
                        reason="The existing IP address is outside your change scope.",
                    ),
                )
            return (
                None,
                None,
                self._build_conflict(
                    row_id=row_id,
                    obj=obj,
                    object_type=object_type,
                    server_key=server_key,
                    interface=interface,
                    vrf=vrf,
                    reason=f"Move the existing IP address to {self._vrf_label(vrf)} and assign it to the selected interface.",
                    ip_obj=source_ip,
                    kind="move_vrf",
                ),
            )

        ip_obj = IPAddress.objects.create(
            # netaddr, as NetBox loads it: post_save receivers and NetBox 4.4's Device.clean() read this value.
            address=netaddr.IPNetwork(str(parsed)),
            assigned_object=interface,
            status="active",
            vrf=vrf,
        )
        return ip_obj, "created", None

    def _apply_confirmed_ip_change(self, *, scope, row_id, parsed, payload, interface, vrf):
        """Recheck and apply one signed IP change while the target row is locked."""
        if payload.get("target_interface") != self._interface_identity(interface):
            raise ValueError("The target interface changed. Refresh the IP data and try again.")
        if payload.get("target_vrf_id") != (vrf.pk if vrf is not None else None):
            raise ValueError("The target VRF changed. Refresh the IP data and try again.")

        kind = payload.get("kind")
        target_vrf_id = vrf.pk if vrf is not None else None

        def apply(ip_obj):
            if payload.get("ip_state") != self._ip_state(ip_obj):
                raise ValueError(
                    "The existing IP address changed after confirmation. Refresh the IP data and try again."
                )
            if kind != "change_prefix" and parse_address_with_prefix(str(ip_obj.address)) != parsed:
                raise ValueError(
                    "The existing IP address changed after confirmation. Refresh the IP data and try again."
                )

            _address_rows, target_rows = self._viewable_rows(scope, parsed, vrf)
            exact_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) == parsed]
            other_prefix_rows = [row for row in target_rows if parse_address_with_prefix(str(row.address)) != parsed]
            if other_prefix_rows and kind != "change_prefix":
                raise ValueError("The destination VRF now contains this host with a different prefix length.")

            if kind == "reassign":
                if len(exact_rows) != 1 or exact_rows[0].pk != ip_obj.pk or ip_obj.vrf_id != target_vrf_id:
                    raise ValueError(
                        "The destination VRF changed after confirmation. Refresh the IP data and try again."
                    )
            elif kind == "move_vrf":
                if exact_rows or ip_obj.vrf_id == target_vrf_id:
                    raise ValueError(
                        "The destination VRF changed after confirmation. Refresh the IP data and try again."
                    )
                ip_obj.vrf = vrf
            elif kind == "change_prefix":
                if (
                    exact_rows
                    or len(other_prefix_rows) != 1
                    or other_prefix_rows[0].pk != ip_obj.pk
                    or ip_obj.vrf_id != target_vrf_id
                ):
                    raise ValueError(
                        "The destination VRF changed after confirmation. Refresh the IP data and try again."
                    )
                ip_obj.address = netaddr.IPNetwork(str(parsed))
            else:
                raise ValueError("IP address confirmation is invalid. Refresh the IP data and try again.")
            ip_obj.assigned_object = interface

        try:
            return update_existing_row(
                self.restricted_queryset(IPAddress, "change").filter(pk=payload.get("ip_pk")), apply
            )
        except IPAddress.DoesNotExist:
            raise ValueError("The existing IP address is no longer available in your change scope.") from None

    def process_ip_sync(
        self, request, selected, assessment, obj, object_type, *, ambiguity_rows, force_intents=None, approved=None
    ):
        """Sync selected IP rows in one transaction with per-row savepoints; a lock conflict retries the batch once."""
        return run_transaction(
            lambda: self._process_ip_sync(
                request,
                selected,
                assessment,
                # Each attempt reads the owner again: a rolled-back attempt leaves its writes on the instance.
                self.get_object(object_type, obj.pk, self._owner_action(request)),
                object_type,
                ambiguity_rows=ambiguity_rows,
                force_intents=force_intents,
                approved=approved,
            )
        )

    def _process_ip_sync(  # noqa: C901
        self,
        request,
        selected,
        assessment,
        obj,
        object_type,
        *,
        ambiguity_rows,
        force_intents=None,
        approved=None,
    ):
        """
        Create or update IP addresses in NetBox from the assessed snapshot rows.

        When the "set Primary IP" toggle is on, the synced IP that matches the snapshot's management
        IP and ends up assigned to one of the object's interfaces is also set as the object's
        ``primary_ip4``/``primary_ip6``.

        Args:
            request (HttpRequest): The current HTTP request.
            selected (dict[str, int | None]): The VRF pk of each selected IP row identifier; None is Global.
                A confirmed row takes the VRF of its signed intent instead.
            assessment (IPAssessment): The snapshot rows and port evidence, assessed for the request user.
            obj (Device | VirtualMachine): The object that owns the target interfaces.
            object_type (str): The synced object type.
            force_intents (dict[str, dict] | None): Confirmed IP changes indexed by canonical row identifier.
            approved (dict[str, IPRowSync] | None): The verified operation that the user approved, by row ID.
                Under the row's locks, a row whose interface or address is not the approved one is refused as changed.
            ambiguity_rows (Iterable[str]): The rows of :meth:`_ambiguity_rows`; more than one on the
                management IP sets no primary IP.

        Returns:
            dict: The per-outcome row lists, errors, conflicts, warnings, the batch mutation state, and
                ``written``: the row IDs whose address now stands as the row asks.

        """
        results = {
            "warnings": [],
            "created": [],
            "updated": [],
            "unchanged": [],
            "failed": [],
            "primary_set": [],
            "primary_no_interface": [],
            "primary_interface_not_eligible": [],
            "skipped_no_interface": [],
            "skipped_by_rule": [],
            "skipped_by_ip_rule": [],
            "errors": {},
            "conflicts": [],
            "changed": [],
            "mutated": False,
            "written": set(),
        }
        mutated_rows = set()

        mgmt_ip = (assessment.mgmt_ip or None) if resolve_set_primary_ip(request) else None
        if mgmt_ip and sum(self._same_host(str(row_id).partition("@")[0], mgmt_ip) for row_id in ambiguity_rows) > 1:
            results["warnings"].append(
                "Primary IP not set: multiple selected source rows match the management IP. Select one row to set it."
            )
            mgmt_ip = None

        server_key = getattr(self, "_post_server_key", None) or self.librenms_api.server_key
        # Each row reads its interface again, so a later row resolves to an interface this sync created.
        scope = SyncViewScope.for_request(request.user, obj, server_key)
        attribution_ids = frozenset(member.pk for member in scope.chassis.attribution_members)
        cached_index, duplicate_cached_rows = self._cached_ip_index(assessment)
        force_intents = force_intents or {}
        approved = approved or {}
        # The interfaces that this attempt created or bound to a port, for rows that approved no interface.
        batch_interface_ids = set()
        create_missing_interfaces = self._create_missing_interfaces(request)
        cached_ports_by_id = index_ip_port_records(assessment.ports_by_id)
        bound_ports_by_id = index_ip_port_records(assessment.bound_ports_by_id)
        interface_creation_state = None
        written = _WrittenRows()
        prelocked_host_locks = self._prelock_ip_hosts(
            scope,
            selected,
            cached_index,
            duplicate_cached_rows,
            force_intents,
        )

        for selected_ip, selected_vrf_id in selected.items():
            row_id = str(selected_ip)
            row_written = False
            display_address = row_id.partition("@")[0]
            # Collect this row's mutations separately: two raw selections can canonicalize to the
            # same row_id, so a failing row must not discard a committed row's key.
            row_mutations = set()
            # The row outcomes publish only when the savepoint commits.
            row_results = []
            row_batch_interface_id = None
            interface_creation_state_before_row = interface_creation_state
            written_before_row = deepcopy(written)
            interfaces_by_port_id_before_row = (
                {key: list(value) for key, value in interface_creation_state["interfaces_by_port_id"].items()}
                if interface_creation_state is not None
                else None
            )
            try:
                # Per-IP savepoint so one bad address rolls back only itself, with its NetBox events, and
                # surfaces a real error, instead of poisoning the whole batch.
                with row_savepoint():
                    row_id = normalize_ip_sync_row_id(selected_ip)
                    if row_id in duplicate_cached_rows:
                        raise ValueError("The cached snapshot contains duplicate rows for this IP address.")
                    ip_data = cached_index.get(row_id)
                    if ip_data is None:
                        raise ValueError("The selected IP address is no longer present in the cached snapshot.")
                    parsed = parse_address_with_prefix(cached_index[row_id]["ip_with_mask"])
                    display_address = str(parsed)

                    force_payload = force_intents.get(row_id)
                    vrf = self._scoped_vrf(
                        scope, force_payload.get("target_vrf_id") if force_payload is not None else selected_vrf_id
                    )
                    # Decided in the VRF this request writes to, before any write; the table pill is a preview.
                    ip_rule = ip_rules_for_request(request).decide(parsed.ip, vrf.pk if vrf is not None else None)
                    if ip_rule is not None:
                        row_results.append(("skipped_by_ip_rule", f"{display_address} ({ip_rule.reason})"))
                        continue
                    if _ip_host_lock_identity(parsed, vrf) not in prelocked_host_locks:
                        _acquire_ip_host_lock(parsed, vrf)

                    # Before any write: a row that a hidden object blocks changes nothing.
                    self._read_viewable_rows(scope, parsed, vrf)
                    target = scope.resolve_ip_interface(ip_data)
                    if target is WITHHELD:
                        raise ValueError(VIEW_SCOPE_REFUSAL)
                    interface = target.interface if isinstance(target, VisibleInterface) else None
                    approval = approved.get(row_id)
                    resolved_id = interface.pk if interface is not None else None
                    if approval is not None and resolved_id != approval.assumptions.interface:
                        # A row that approved no interface may use one that an earlier row of this batch created or bound.
                        if not (approval.assumptions.interface is None and resolved_id in batch_interface_ids):
                            raise _ApprovedRowChanged("assumptions.interface")

                    if interface is None and create_missing_interfaces:
                        resolved, interface_creation_state = self._create_interface_for_ip(
                            obj,
                            ip_data,
                            cached_ports_by_id,
                            assessment.interface_name_field,
                            server_key,
                            interface_creation_state=interface_creation_state,
                            attribution_ids=attribution_ids,
                        )
                        interface = resolved.interface
                        written.interface_ids.add(interface.pk)
                        if resolved.created:
                            written.created_interface_ids.add(interface.pk)
                        row_mutations.add(row_id)
                        if interface.pk not in batch_interface_ids:
                            if approval is not None:
                                self._check_created_interface(approval, resolved)
                            row_batch_interface_id = interface.pk
                            batch_interface_ids.add(interface.pk)

                    if interface is not None:
                        locked_interface, owner = self._lock_target_interface(
                            obj, interface, interface_creation_state, attribution_ids=attribution_ids
                        )
                        if locked_interface is None:
                            raise ValueError(
                                "The matched NetBox interface is no longer available in your view scope. "
                                "Refresh the IP data and try again."
                            )
                        interface = locked_interface
                        # The binding and the owner's platform are read under the lock.
                        if not name_match_may_be_port(
                            locked_interface, server=server_key, port_id=ip_data.get("port_id")
                        ):
                            raise ValueError(STALE_INTERFACE_REFUSAL)
                        if isinstance(target, VisibleInterface):
                            # Resolve the port again under the owner lock: another interface may hold it now.
                            current = scope.resolve_ip_interface(ip_data)
                            if current is WITHHELD:
                                raise ValueError(VIEW_SCOPE_REFUSAL)
                            if not isinstance(current, VisibleInterface) or current.interface.pk != locked_interface.pk:
                                raise ValueError(STALE_INTERFACE_REFUSAL)
                        blocked = interface_rules_for_request(request).first_blocked_port(
                            ip_assignment_ports(
                                cached_ports_by_id,
                                bound_ports_by_id,
                                ip_data.get("port_id"),
                                locked_interface,
                                server_key,
                                owner,
                            ),
                            PortDisclosure(request.user, server_key),
                        )
                        if blocked is not None:
                            raise PortSyncBlocked(*blocked)

                    # This row ends in obj.save() (primary_ip) when it matches the management
                    # address, so it takes BOTH an ipam_ipaddress and a dcim_device row lock.
                    is_primary_candidate = bool(mgmt_ip) and self._same_host(str(parsed), mgmt_ip)

                    if interface is None:
                        # No matching NetBox interface — the row is stale, the interface isn't
                        # synced yet, or _match_interface refused an ambiguous port_id. Writing
                        # here would either drop an existing IP's binding (assigned_object=None)
                        # or create an unassigned/global address, both of which violate the
                        # interface-assigned model. Skip the row instead of corrupting state.
                        if is_primary_candidate:
                            row_results.append(("primary_no_interface", display_address))
                        else:
                            row_results.append(("skipped_no_interface", display_address))
                        continue

                    if is_primary_candidate:
                        # Lock obj's row BEFORE the address write, so this path takes the same
                        # Device -> IPAddress lock order as the migrate move views. The reverse
                        # order closes a deadlock cycle with a concurrent donor move.
                        if self.relock_scoped_row(type(obj), pk=obj.pk) is None:
                            raise type(obj).DoesNotExist(f"{type(obj).__name__} {obj.pk} no longer exists")

                    # The actions that the address write needs; the Primary IP below can move the address out of them.
                    ip_actions = None
                    if force_payload is not None:
                        ip_obj = self._apply_confirmed_ip_change(
                            scope=scope,
                            row_id=row_id,
                            parsed=parsed,
                            payload=force_payload,
                            interface=interface,
                            vrf=vrf,
                        )
                        # update_existing_row read the change scope back.
                        self._require_saved_in_scope(ip_obj, request.user)
                        ip_actions = ("change",)
                        row_results.append(("updated", display_address))
                        row_mutations.add(row_id)
                        row_written = True
                    else:
                        # Read again under the row locks: the first read only refuses early.
                        viewable_rows = self._viewable_rows(scope, parsed, vrf)
                        vrf_id = vrf.pk if vrf is not None else None
                        if approval is not None and (
                            address_ids_text(vrf_address_ids(viewable_rows[0], vrf_id))
                            != approval.assumptions.addresses
                        ):
                            raise _ApprovedRowChanged("assumptions.addresses")
                        ip_obj, outcome, conflict = self._classify_ip_change(
                            viewable_rows=viewable_rows,
                            row_id=row_id,
                            parsed=parsed,
                            ip_data=ip_data,
                            obj=obj,
                            object_type=object_type,
                            server_key=server_key,
                            interface=interface,
                            vrf=vrf,
                        )
                        if conflict is not None:
                            logger.info(
                                "IP sync skipped %s in VRF %s pending confirmation: %s",
                                row_id,
                                conflict["target_vrf"],
                                conflict["reason"],
                            )
                            row_results.append(("conflicts", conflict))
                            continue
                        if outcome == "created":
                            self._require_saved_in_scope(ip_obj, request.user, "add")
                        ip_actions = {"created": ("add",), "updated": ("change",)}.get(outcome)
                        row_results.append((outcome, display_address))
                        row_written = True
                        if outcome in {"created", "updated"}:
                            row_mutations.add(row_id)

                    for ip_action in ip_actions or ():
                        written.address_ids[ip_action].add(ip_obj.pk)

                    # Primary-IP auto-match for the management IP. The no-interface case is
                    # handled above (the row was skipped before any write), so here the IP is
                    # guaranteed interface-assigned and can satisfy NetBox's primary constraint.
                    if is_primary_candidate:
                        try:
                            if self._set_primary_ip(obj, ip_obj, interface):
                                if ip_actions is not None:
                                    self._require_saved_in_scope(ip_obj, request.user, *ip_actions)
                                row_results.append(("primary_set", display_address))
                                row_mutations.add(row_id)
                        except _PrimaryIPNotEligible:
                            row_results.append(("primary_interface_not_eligible", display_address))

                    # An address or the primary IP of this row can move a row that the sync wrote out of the scopes.
                    self._require_written_rows_in_scope(written, type(interface))

            except Exception as exc:
                if classify_conflict(exc):
                    raise
                # The savepoint dropped the row's interface, so the catalog drops it too.
                batch_interface_ids.discard(row_batch_interface_id)
                interface_creation_state = interface_creation_state_before_row
                written = written_before_row
                if interface_creation_state is not None:
                    interface_creation_state["interfaces_by_port_id"].clear()
                    interface_creation_state["interfaces_by_port_id"].update(interfaces_by_port_id_before_row)
                # The row's savepoint rolled back, so drop only this row's keys.
                row_mutations.clear()
                row_results.clear()
                row_written = False
                if isinstance(exc, _ApprovedRowChanged):
                    # The savepoint dropped any write of the row; the restore puts the row back to select again.
                    # The path is a fixed name of a signed field that the writer sets, never error text.
                    # nosemgrep: caught-error-text  # noqa: ERA001
                    results["changed"].append((display_address, exc.path))
                    continue
                detail = exception_text_for(exc, IPAddress, request.user)
                if isinstance(exc, PortSyncBlocked):
                    # The interface rules refused the create: an expected outcome, not an error.
                    logger.info("IP sync skipped %s: %s", row_id, exc)
                    results["skipped_by_rule"].append(f"{display_address} ({detail})")
                else:
                    logger.warning("IP sync failed for %s: %s", row_id, exc, exc_info=True)
                    results["failed"].append(display_address)
                    results["errors"][display_address] = detail or type(exc).__name__
            finally:
                # `finally`, not `else`: the conflict and no-interface paths leave the row with
                # `continue`, which skips an `else` clause but keeps their committed writes.
                mutated_rows.update(row_mutations)
                if row_written:
                    results["written"].add(row_id)
                for key, value in row_results:
                    results[key].append(value)

        results["mutated"] = bool(mutated_rows)
        return results

    def display_sync_results(self, request, results):
        """Display flash messages summarizing the IP sync results."""
        for warning in results["warnings"]:
            messages.warning(request, warning)
        for address, path in results["changed"]:
            messages.warning(request, STALE_ROW.format(address, path))
        if results["created"]:
            messages.success(request, f"Created IP addresses: {', '.join(results['created'])}")
        if results["updated"]:
            messages.success(request, f"Updated IP addresses: {', '.join(results['updated'])}")
        if results.get("primary_set"):
            messages.success(request, f"Set as Primary IP: {', '.join(results['primary_set'])}")
        if results.get("primary_no_interface"):
            messages.warning(
                request,
                "Primary IP not set for "
                f"{', '.join(results['primary_no_interface'])} — no NetBox interface for this IP. "
                "Sync interfaces first, then re-run.",
            )
        if results.get("primary_interface_not_eligible"):
            messages.warning(
                request,
                "Primary IP not set for "
                f"{', '.join(results['primary_interface_not_eligible'])} — the matched interface is not eligible "
                "(it is outside this virtual chassis or is a management-only interface).",
            )
        if results.get("skipped_by_rule"):
            messages.warning(
                request,
                f"Skipped (the interface rules refuse the interface): {', '.join(results['skipped_by_rule'])}.",
            )
        if results.get("skipped_by_ip_rule"):
            messages.warning(
                request,
                f"Skipped: {', '.join(results['skipped_by_ip_rule'])}.",
            )
        if results.get("skipped_no_interface"):
            messages.warning(
                request,
                "Skipped (no matching NetBox interface): "
                f"{', '.join(results['skipped_no_interface'])}. Sync interfaces first, then re-run.",
            )
        if results["unchanged"]:
            messages.warning(
                request,
                f"IP addresses already exist: {', '.join(results['unchanged'])}",
            )
        if results["failed"]:
            errors = results.get("errors", {})
            detail = ", ".join(f"{ip} ({errors[ip]})" if errors.get(ip) else ip for ip in results["failed"])
            messages.error(request, f"Failed to sync IP addresses: {detail}")


class _VRFCreateRefusedError(Exception):
    """A Create VRF precondition failed; the message is safe to show the caller."""


def _vrf_collision_refusal(user, name, rd, *, collided=False):
    """
    Return the refusal for a VRF that holds *name* or *rd*, or ``None`` when none does.

    Only a user who may view every colliding VRF is told about it. *collided* means NetBox's
    unique check reported a collision, so a VRF that is gone again by the re-read still refuses.
    """
    clash = VRF.objects.filter(Q(name=name) | Q(rd=rd)) if rd is not None else VRF.objects.filter(name=name)
    clash_pks = set(clash.values_list("pk", flat=True))
    if not clash_pks and not collided:
        return None
    visible_pks = set(visible_to(VRF.objects.all(), user).filter(pk__in=clash_pks).values_list("pk", flat=True))
    if not clash_pks or visible_pks != clash_pks:
        return _VRFCreateRefusedError("NetBox cannot create this VRF. Refresh the IP data and try again.")
    return _VRFCreateRefusedError(
        f"NetBox already has a VRF named '{name}' or with that route distinguisher. Refresh the IP data and try again."
    )


class CreateVRFFromIPRowView(SyncIPAddressesView):
    """
    Create the NetBox VRF that one IP row's LibreNMS VRF names, when NetBox has none.

    Only the row ID comes from the POST. The row and its LibreNMS VRF identity are re-derived from
    the stored snapshot through the same assessment the table renders, and a row that does not
    carry ``vrf_create_url`` is refused, so the button and this endpoint cannot disagree. The
    action creates the VRF only: the row's normal suggestion then preselects it for the IP sync.
    """

    def _required_permissions(self, object_type):
        """Return the POST permissions for the owner model this request targets."""
        if object_type == "device":
            owner_model = Device
        elif object_type == "virtualmachine":
            owner_model = VirtualMachine
        else:
            raise Http404("Invalid object type.")
        return {"POST": [("view", owner_model), ("add", VRF)]}

    def post(self, request, object_type, pk):
        """Create one missing NetBox VRF from a snapshot IP row's LibreNMS VRF identity."""
        self.required_object_permissions = self._required_permissions(object_type)
        if error := self.require_all_permissions("POST"):
            return error
        obj = self.get_object(object_type, pk)
        server_key = self.rebind_api_for_posted_server(request.POST)
        if server_key is None:
            messages.error(request, "Selected LibreNMS server is no longer configured.")
            return self.tab_answer(request, obj)
        self._post_server_key = server_key
        if isinstance(obj, Device) and build_migrated_context(obj, server_key).get("migrated_to_marker"):
            messages.error(request, "This LibreNMS source has been migrated and is read-only.")
            return self.tab_answer(request, obj)
        assessment = self.assess_cached_snapshot(obj)
        if assessment is None:
            messages.error(request, "Cache has expired. Please refresh the IP data.")
            return self.tab_answer(request, obj)
        try:
            identity = self._creatable_vrf_identity(assessment, request.POST.get("create_vrf"))
            with atomic_with_events():
                vrf = self._create_vrf(request, identity)
        except _VRFCreateRefusedError as refusal:
            messages.error(request, str(refusal))
            return self.tab_answer(request, obj)
        rd_text = f"route distinguisher {vrf.rd}" if vrf.rd else "no route distinguisher"
        messages.success(
            request,
            f"Created NetBox VRF '{vrf.name}' with {rd_text}. The IP rows on this VRF now select it; "
            "sync them to assign the addresses.",
        )
        return self.tab_answer(request, obj)

    def _creatable_vrf_identity(self, assessment, raw_row_id):
        """
        Find the posted row among the assessed snapshot rows and return its LibreNMS VRF identity.

        Args:
            assessment (IPAssessment): The stored snapshot, assessed for the request user.
            raw_row_id (str | None): The posted row ID.

        Returns:
            dict: The row's ``{"name", "rd"}`` LibreNMS VRF identity.

        Raises:
            _VRFCreateRefusedError: When the row does not carry the Create VRF action, or an IP mapping
                ignores its address.

        """
        try:
            row_id = normalize_ip_sync_row_id(raw_row_id)
        except ValueError:
            raise _VRFCreateRefusedError("The Create VRF request names no valid IP row.") from None
        index, duplicates = index_ip_sync_rows(assessment.rows, assessment.ports)
        row = index.get(row_id) if row_id not in duplicates else None
        if row is not None and row.get("can_create_vrf"):
            # As in the IP sync: the VRF does not exist yet, so only a mapping without a VRF can match.
            ip_rule = ip_rules_for_request(self.request).decide(parse_address_with_prefix(row["ip_with_mask"]).ip, None)
            if ip_rule is not None:
                raise _VRFCreateRefusedError(
                    f"IP row {row_id} is not synced, so the NetBox VRF is not created: {ip_rule.reason}."
                )
        if row is None or not row.get("can_create_vrf"):
            raise _VRFCreateRefusedError(
                f"IP row {row_id} has no LibreNMS VRF that NetBox lacks. Refresh the IP data and try again."
            )
        return row["librenms_vrf"]

    @staticmethod
    def _create_vrf(request, identity):
        """
        Create the VRF, refusing a name or route distinguisher that NetBox now holds.

        Args:
            request (HttpRequest): The current request (for the acting user).
            identity (dict): The LibreNMS VRF ``{"name", "rd"}`` identity.

        Returns:
            VRF: The created VRF.

        Raises:
            _VRFCreateRefusedError: When the VRF exists now, is invalid, or is outside the add grant.

        """
        name = identity["name"]
        rd = identity["rd"] or None
        # Serializes two creates of one name; NetBox's unique RD constraint settles the RD race.
        acquire_advisory_transaction_lock(vrf_create_lock_identity(name))
        if (refusal := _vrf_collision_refusal(request.user, name, rd)) is not None:
            raise refusal
        vrf = VRF(name=name, rd=rd)
        try:
            with atomic_with_events():
                vrf.full_clean()
                vrf.save()
        except (ValidationError, IntegrityError) as exc:
            # A VRF with this RD can commit after the check. Only an IntegrityError that a VRF explains is refused.
            # Only the error code is read, never its text.
            # nosemgrep: caught-error-text  # noqa: ERA001
            collided = any(error.code == "unique" for error in getattr(exc, "error_dict", {}).get("rd", []))
            if (refusal := _vrf_collision_refusal(request.user, name, rd, collided=collided)) is not None:
                raise refusal from exc
            if isinstance(exc, IntegrityError):
                raise
            detail = exception_text_for(exc, VRF, request.user)
            raise _VRFCreateRefusedError(f"NetBox does not accept the LibreNMS VRF '{name}': {detail}") from exc
        # The model-level grant says nothing about WHICH VRFs the user may add; a constrained grant rolls back.
        if not saved_in_scope(vrf, request.user, "add"):
            raise _VRFCreateRefusedError(f"You may not add the NetBox VRF '{name}'.")
        return vrf
