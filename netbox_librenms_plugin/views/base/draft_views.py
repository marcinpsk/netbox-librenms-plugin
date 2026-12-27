"""
The draft endpoints that every sync tab on the server selection draft shares.

A draft view resolves the subject, the server and the stored snapshot of one request. A draft command
is a compare-and-set on the draft ID and the revision that the client acknowledged: it answers 204 with
the new revision in ``X-Draft-Revision`` and the count of selected rows that the page does not show in
``X-Draft-Hidden``, with the digest of these rows in ``X-Draft-Hidden-Rows``, or 409 when the draft is not
the one the client names (another window changed it, or a data refresh replaced it); then nothing changed.
"""

import json
from dataclasses import dataclass

from dcim.models import Device
from django.contrib import messages
from django.core.exceptions import BadRequest
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views import View
from virtualization.models import VirtualMachine

from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.librenms_api import LibreNMSAPI
from netbox_librenms_plugin.selection_draft import Assignment, DraftConflict, Intent
from netbox_librenms_plugin.server_mappings import mapped_device_servers
from netbox_librenms_plugin.sync_rows import (
    HIDDEN_HEADER,
    HIDDEN_ROWS_HEADER,
    RESULTS_STALE_EVENT,
    REVISION_HEADER,
    ROW_UNAVAILABLE,
    hidden_digest,
)
from netbox_librenms_plugin.views.mixins import LibreNMSPermissionMixin, NetBoxObjectPermissionMixin

# The page of the submit did not show each row that the submit would write.
UNDISCLOSED_SELECTION = "The tab did not show every selected row, so nothing was synced. Review the tab and sync again."
# The selected rows that a submit refuses for one reason; the names in brackets are the changed facts, or the
# reason of the group.
STALE_ROWS = "{}: not synced, changed after the selection ({}). Select again."
INCOMPLETE_ROWS = "{}: not synced, {}."
UNAPPROVED_ROWS = "{}: not synced, the approval is missing or too old. Select again."
WITHDRAWN_ROWS = "{}: cannot be synced now ({}), so no longer selected."
BLOCKED_ROWS = "{}: not synced, because of a dependency on {}, which was not synced."
UNORDERED_ROWS = "{}: not synced, because these changes depend on each other ({}). Sync them one at a time."


@dataclass(frozen=True)
class ApprovedRows:
    """
    What a bulk submit does with the selected rows of its claim.

    ``operations`` holds the approved operation of each row by row key. ``withdrawn`` holds the keys of the rows
    that offer no operation now: the user cannot unselect these, so the submit takes them off the selection.
    ``refusals`` holds one text per reason, which is true once the draft is settled.
    """

    operations: dict
    withdrawn: frozenset
    refusals: tuple


def results_stale(*, closes_dialog=False):
    """
    Return the HX-Trigger events that make the page read the tab again, and with *closes_dialog* close its dialog.

    The browser fires them in this order: the read waits already when the dialog closes, so the page returns the
    focus after the read replaced the rows.
    """
    return {RESULTS_STALE_EVENT: None, **({"closeModal": None} if closes_dialog else {})}


def owner_model(object_type):
    """Return the model of a sync subject URL's ``object_type``."""
    if object_type == "device":
        return Device
    if object_type == "virtualmachine":
        return VirtualMachine
    raise Http404("Unsupported sync object type.")


class DraftView(LibreNMSPermissionMixin, NetBoxObjectPermissionMixin, View):
    """
    Resolve the subject, the server and the snapshot of one request on the user's selection draft of a tab.

    The draft holds only the user's own selection, so the tab's view permissions are enough; the
    submit checks the write permissions. The URL query names the server and the page query.
    """

    # The DraftTab of the tab.
    draft_tab = None

    def subject(self, request, object_type, pk):
        """
        Return the subject, its server key and its snapshot (None when there is none), or an error response.

        Raises:
            Http404: The subject is outside the view scope, or the server is not mapped to it.

        """
        model = owner_model(object_type)
        self.required_object_permissions = {request.method: [("view", model)]}
        if error := self.require_object_permissions_json(request.method):
            return None, None, None, error
        obj = self.visible_object_or_404(model, pk=pk)
        server_key = request.GET.get("server_key")
        # A key that names no configured server reads no cache namespace, also when a mapping names it.
        if (
            not isinstance(server_key, str)
            or server_key not in LibreNMSAPI.get_available_servers()
            or server_key not in mapped_device_servers(obj, active_server=server_key)
        ):
            raise Http404("LibreNMS server is not mapped to this object.")
        return obj, server_key, self.read_snapshot(request, obj, server_key), None

    def read_snapshot(self, request, obj, server_key):
        """Return the stored snapshot of the tab, or None when there is none that the tab shows the user."""
        return source_cache.read(obj, self.draft_tab.resource, server_key)

    def canonical_row_key(self, value):
        """Return *value* when it is a canonical row key of the tab; else raise BadRequest."""
        if self.draft_tab.is_row_key(value):
            return value
        raise BadRequest("The request names no valid row.")


class DraftCommandView(DraftView):
    """A command on the user's draft of a tab: a compare-and-set on the draft that the client acknowledged."""

    # The draft writer of the page reads the status, the headers and a JSON body: it shows no page of a refusal.
    answers_json = True

    @staticmethod
    def draft_version(data):
        """Return the draft ID and the expected revision that a command names."""
        try:
            return str(data["draft_id"]), int(data["expected_revision"])
        except (KeyError, TypeError, ValueError):
            raise BadRequest("A draft command names its draft and revision.") from None

    def shown(self, request):
        """Return the row keys that the page of the command shows."""
        try:
            return self.draft_tab.row_keys(request.POST.get("shown"))
        except ValueError:
            raise BadRequest("A draft command states the rows that its page shows.") from None

    @staticmethod
    def acknowledge(draft, shown, trigger=None, body=None):
        """Return the answer of an applied command: the state that it left in *draft*, for a page that shows *shown*."""
        response = HttpResponse(status=204) if body is None else JsonResponse(body)
        response[REVISION_HEADER] = str(draft.revision)
        hidden = draft.hidden(shown)
        response[HIDDEN_HEADER] = str(len(hidden))
        response[HIDDEN_ROWS_HEADER] = hidden_digest(hidden)
        if trigger is not None:
            response["HX-Trigger"] = json.dumps(trigger)
        return response

    @staticmethod
    def conflict():
        """Return the answer of a command that named another draft or revision."""
        return HttpResponse(status=409)

    def draft(self, request, obj, server_key, snapshot):
        """Return the stored draft of the snapshot that the command read; None (a conflict) when a newer one replaced it."""
        return self.draft_tab.find(request, obj, server_key, snapshot) if snapshot is not None else None

    def row_evidence(self, request, obj, server_key, row_key, token):
        """
        Return *token* when it signs the operation of the row *row_key* for this user, subject and server.

        Raises:
            BadRequest: The token is not such a token.

        """
        operation = self.draft_tab.authentic_operation(request, obj, server_key, token)
        if operation is not None and self.draft_tab.operation_key(operation) == row_key:
            return token
        raise BadRequest(f"The request carries no evidence of row {row_key}.")

    def posted_assignments(self, request, obj, server_key):
        """
        Return the assignments that the request posts: ``{row_key: {"state", "token"}}`` as JSON.

        A selection carries the confirmation-intent token of its row's operation.

        Raises:
            BadRequest: The body is not such a JSON object.

        """
        try:
            data = json.loads(request.POST.get("assignments"))
        except (TypeError, ValueError):
            raise BadRequest("The assignments are not JSON.") from None
        if not isinstance(data, dict) or not data:
            raise BadRequest("The assignments name no row.")
        assignments = {}
        for row_key, value in data.items():
            self.canonical_row_key(row_key)
            try:
                intent = Intent(value["state"])
                token = value["token"] if intent is Intent.ON else None
            except (KeyError, TypeError, ValueError):
                raise BadRequest(f"The assignment of row {row_key} is not valid.") from None
            assignments[row_key] = (
                Assignment(intent, self.row_evidence(request, obj, server_key, row_key, token))
                if intent is Intent.ON
                else Assignment(intent)
            )
        return assignments


class DraftSelectionView(DraftCommandView):
    """Set the absolute selection state of rows in the user's draft; the page's unload beacon posts here too."""

    def post(self, request, object_type, pk):
        """Apply one batch of row states: ``draft_id``, ``expected_revision``, ``shown`` and ``assignments`` (JSON)."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        draft_id, expected_revision = self.draft_version(request.POST)
        shown = self.shown(request)
        assignments = self.posted_assignments(request, obj, server_key)
        if (draft := self.draft(request, obj, server_key, snapshot)) is None:
            return self.conflict()
        # A clear of a row that the draft does not hold stores no row; the batch still takes one revision.
        held = draft.entries()
        assignments = {key: value for key, value in assignments.items() if value.intent == Intent.ON or key in held}
        try:
            draft.assign(draft_id, expected_revision, assignments)
        except DraftConflict:
            return self.conflict()
        return self.acknowledge(draft, shown)


class DraftClearView(DraftCommandView):
    """Clear the selection of the rows that the page does not show, in the user's draft."""

    def post(self, request, object_type, pk):
        """Take the selection of every row outside ``shown``; the rows keep their choices."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        draft_id, expected_revision = self.draft_version(request.POST)
        shown = self.shown(request)
        if (draft := self.draft(request, obj, server_key, snapshot)) is None:
            return self.conflict()
        try:
            draft.clear(draft_id, expected_revision, shown)
        except DraftConflict:
            return self.conflict()
        return self.acknowledge(draft, shown)


class DraftSubmitMixin:
    """
    The submits of a tab on the draft: a claim of the selection, a row action, and a confirmation dialog.

    A bulk submit takes the whole selection (a claim) and puts back what it did not write. A row action and a
    confirmation take only the rows that they wrote out of the selection.
    """

    # The DraftTab of the tab.
    draft_tab = None

    @staticmethod
    def posted_revision(request):
        """Return the draft revision that the page names, or None when it names none."""
        try:
            return int(request.POST.get("expected_revision"))
        except (TypeError, ValueError):
            return None

    def claim(self, request, draft):
        """
        Claim the selection of *draft* for a bulk submit.

        Returns:
            tuple[Claim, Disclosure]: The claimed rows, and what the page of the submit showed.

        Raises:
            DraftConflict: The page names another draft or revision, or none.
            BadRequest: The page names a draft but does not state what it shows.

        """
        if draft is None or "draft_id" not in request.POST:
            raise DraftConflict("A newer snapshot replaced the draft, or the page names none.")
        disclosure = self.draft_tab.disclosure(request.POST)
        return draft.claim(str(request.POST.get("draft_id")), self.posted_revision(request)), disclosure

    def approved_rows(self, request, obj, server_key, entries, offered, verification, *, labels=None, reasons=None):
        """
        Return what a bulk submit does with each selected row of its claim, and why it refuses a row.

        A row that changed nothing itself can be refused with its dependency group: its text names the
        rows that it depends on.

        Args:
            request (HttpRequest): The submit.
            obj (Device | VirtualMachine): The subject of the sync page.
            server_key (str): The LibreNMS server of the tab.
            entries (Mapping[str, Entry]): The entries of the claim.
            offered (dict): What each row offers now with the choices of the claim, from ``DraftTab.offered``.
            verification (RowVerification): The verification of the claimed tokens against *offered*.
            labels (Mapping[str, str] | None): The names of the rows, for a tab whose row keys say nothing to the user.
            reasons (Mapping[str, str] | None): Why a row offers no operation, for a tab that knows it.

        Returns:
            ApprovedRows: The rows by outcome, and the texts of the refused rows.

        """
        tab, reasons = self.draft_tab, reasons or {}

        def names(keys):
            return ", ".join((labels or {}).get(key) or tab.row_label(key) for key in keys)

        problems = {
            key: tab.selection_problem(request, obj, server_key, entry, offered.get(key))
            for key, entry in entries.items()
            if entry.is_selected and key not in verification.approved
        }
        # The row keys of each reason: the text, the detail that it names, and the group that has it.
        refused = {}
        for key, problem in problems.items():
            if problem == "withdrawn":
                reason = (WITHDRAWN_ROWS, reasons.get(key) or ROW_UNAVAILABLE, None)
            elif problem == "incomplete":
                reason = (INCOMPLETE_ROWS, reasons.get(key) or offered[key].path, None)
            elif problem == "changed":
                alone = tab.verify_tokens(request, obj, server_key, [entries[key].evidence], offered)
                reason = (STALE_ROWS, ", ".join(path for _keys, changed in alone.stale for path in changed), None)
            elif problem is not None:
                reason = (UNAPPROVED_ROWS, "", None)
            else:
                keys, paths = next(group for group in verification.stale if key in group[0])
                if causes := [other for other in keys if problems[other] is not None]:
                    reason = (BLOCKED_ROWS, names(causes), None)
                else:
                    reason = (UNORDERED_ROWS, ", ".join(paths), keys)
            refused.setdefault(reason, []).append(key)
        return ApprovedRows(
            operations=verification.approved,
            withdrawn=frozenset(key for key, problem in problems.items() if problem == "withdrawn"),
            refusals=tuple(text.format(names(keys), detail) for (text, detail, _group), keys in refused.items()),
        )

    @staticmethod
    def report_refusals(request, approval):
        """Tell the user which rows a settled submit refused; *approval* is None for a submit without a claim."""
        for text in approval.refusals if approval is not None else ():
            messages.warning(request, text)

    @staticmethod
    def undisclosed(draft, claim, normalize=None):
        """Put back the whole claim, and return the refusal of a submit whose page did not show each row."""
        draft.restore(claim, claim.entries, normalize=normalize)
        return HttpResponse(UNDISCLOSED_SELECTION, status=409)

    def settle(self, request, draft, claim, consumed, withdrawn=frozenset(), normalize=None):
        """
        Take the *consumed* rows out of the selection; every other row of a claim goes back. A row keeps its choices.

        Args:
            request (HttpRequest): The submit.
            draft (SelectionDraft | None): The draft of the snapshot, or None when none is stored.
            claim (Claim | None): The claim of a bulk submit.
            consumed (Set[str]): The keys of the rows that the submit wrote, or that offer no operation now.
            withdrawn (Set[str]): The keys of the rows of a claim that offer no operation now, for a tab whose selected
                rows take other rows: these can be taken again.
            normalize (Callable | None): What the draft keeps of the rows that a selected row requires, for a tab
                that takes them (``SelectionDraft.restore``).

        """
        if claim is not None:
            consumed = consumed & claim.entries.keys()
            rest = claim.entries.keys() - consumed - withdrawn
            draft.restore(claim, rest, consumed=consumed, withdrawn=withdrawn, normalize=normalize)
        elif draft is not None:
            draft.release(self.posted_revision(request), consumed, normalize=normalize)

    @staticmethod
    def name_revision(response, draft):
        """
        Name in *response* the revision that the submit left in *draft*, for the input made during the submit.

        Without the name the draft of the page is stale: another window changed it meanwhile.
        """
        if draft is not None and not draft.changed_since_claim:
            response[REVISION_HEADER] = str(draft.revision)
        return response

    def in_place_answer(self, request, draft=None, *, closes_dialog=False):
        """
        Answer an htmx action of the tab: the messages, and the event that makes the page read the tab again.

        The answer names no URL: the page reads its current destination through its navigation scheduler,
        so a late answer never takes the browser back over a newer navigation.
        """
        response = render(request, "inc/messages.html")
        # Only the out-of-band messages swap; the target of the posting form stays as it is.
        response["HX-Reswap"] = "none"
        response["HX-Trigger"] = json.dumps(results_stale(closes_dialog=closes_dialog))
        return self.name_revision(response, draft)

    @staticmethod
    def nothing_checked_answer(request, tab_url):
        """Answer a dialog that confirms no change: the message, while the dialog stays open, or a redirect."""
        messages.error(request, "No change is checked. Check each change that you want to confirm.")
        if not request.htmx:
            return redirect(tab_url)
        response = render(request, "inc/messages.html")
        response["HX-Reswap"] = "none"
        return response


class DraftRowView(DraftView):
    """Answer one row as the tab's table renders it, for the page's row read."""

    def row_html(self, request, obj, server_key, snapshot, draft, row_key):
        """Return the ``<tr>`` of the row, or None when no current row has *row_key*."""
        raise NotImplementedError

    def get(self, request, object_type, pk, row_key):
        """Render the ``<tr>`` of the row *row_key* from the stored snapshot and the user's draft."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        if snapshot is None:
            raise Http404("The snapshot is not available.")
        # Only a load of the tab starts a draft: the user can have one of another scope in another window.
        draft = self.draft_tab.peek(request, obj, server_key, snapshot)
        html = self.row_html(request, obj, server_key, snapshot, draft, row_key)
        if html is None:
            raise Http404("No current row has this key.")
        response = HttpResponse(html)
        # Per-viewer selection state.
        response["Cache-Control"] = "no-store"
        return response
