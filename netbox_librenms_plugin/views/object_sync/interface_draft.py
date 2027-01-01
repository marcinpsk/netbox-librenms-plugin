"""
The commands, the row read and the dialogs of the Interfaces tab on the user's selection draft.

A command reads one revision of the draft, plans the rows with the choices that it leaves, computes the
rows that the selected rows require, and stores the result in one compare-and-set. Its answer names the
state of each shown row, so the page decides nothing itself.
"""

import json
from collections.abc import Collection
from dataclasses import dataclass, replace
from types import MappingProxyType

from django.core.exceptions import BadRequest
from django.http import Http404, HttpResponse
from django.shortcuts import render

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.assessment.interfaces import port_vlans
from netbox_librenms_plugin.assessment.vlans import GLOBAL, choice_group, scope_choice
from netbox_librenms_plugin.required_rows import with_required_rows
from netbox_librenms_plugin.selection_draft import NO_ENTRY, DraftConflict, Intent, hidden_selection
from netbox_librenms_plugin.sync_cache import SyncTab
from netbox_librenms_plugin.tables.interfaces import vlan_lines
from netbox_librenms_plugin.tables.vlans import scope_options
from netbox_librenms_plugin.utils import coerce_model_pk
from netbox_librenms_plugin.views.base.draft_views import DraftCommandView, DraftRowView, DraftView, results_stale
from netbox_librenms_plugin.views.base.interfaces_view import (
    INTERFACE_DRAFT,
    MEMBER_CHOICE,
    VLANS_CHOICE,
    interface_choices,
    row_labels,
)
from netbox_librenms_plugin.views.object_sync.cache_status import require_available_snapshot
from netbox_librenms_plugin.views.object_sync.devices import DeviceInterfaceTableView
from netbox_librenms_plugin.views.object_sync.vms import VMInterfaceTableView


# The most interfaces that a refusal names.
_MAX_NAMES = 3


class _CommandRefusal(Exception):
    """A refusal whose *text* is for the user: the answer shows it. The text of no other exception is shown."""

    def __init__(self, text, status=400):
        super().__init__(text)
        self.text = text
        self.status = status


def _with_choice(entry, name, value):
    """Return *entry* with one choice set."""
    return replace(entry, choices=MappingProxyType({**entry.choices, name: value}))


class _Rows:
    """The rows of the tab as one state of the draft plans them, for the user of one request."""

    def __init__(self, request, obj, server_key, computed):
        self._scope = (request, obj, server_key)
        self._context = intent.context_for(request.user, obj, server_key)
        self.computed = computed
        self.requirements = computed["requirements"]
        self._by_key = {row["row_key"]: row for row in computed["table_rows"] if row["row_key"] is not None}
        # What each row offers to a selection now, by row key.
        self.offered = INTERFACE_DRAFT.offered(computed["table_rows"])

    def row(self, row_key):
        """Return the computed row with *row_key*; raise Http404 when the tab has none."""
        if row_key not in self._by_key:
            raise Http404("No current interface row has this key.")
        return self._by_key[row_key]

    def refused(self, entries):
        """Return the problem of each row of *entries* that the user must select again or clear, by row key."""
        return INTERFACE_DRAFT.refused_rows(*self._scope, entries, self.offered)

    def picked(self, entries):
        """Return the keys of the rows that the page shows as selected: the live ones, and those without a member."""
        return {key for key, entry in entries.items() if entry.is_selected} - self.refused(entries).keys()

    def live(self, entries):
        """Return the keys of the selected rows of *entries* that a submit would write."""
        return {key for key in self.picked(entries) if self.operation(key) is not None}

    def operation(self, row_key):
        """Return the operation that a row offers, or None, also for a row that the tab does not have."""
        return self._by_key[row_key]["plan"].operation if row_key in self._by_key else None

    def token(self, row_key):
        """Return the token of a row that the page counts, or that a bulk choice changed; None without an operation."""
        return self._by_key[row_key]["plan"].evidence(self._context)


@dataclass(frozen=True)
class _Change:
    """What one command changes, before the rows that the selected rows require are computed."""

    entries: dict
    auto_select: bool | None = None
    # The rows that a bulk choice can change while the page shows them as selected: a submit writes them after it.
    kept: Collection = frozenset()
    # The rows whose cells the command changes.
    rows: Collection = frozenset()
    # The rows that the user selects.
    picked: Collection = frozenset()


class _InterfaceDraftView:
    """A draft view of the Interfaces tab of a device or a virtual machine."""

    draft_tab = INTERFACE_DRAFT

    def subject(self, request, object_type, pk):
        """Resolve the request as ``DraftView.subject`` does, and bind the view of the tab to it."""
        obj, server_key, snapshot, error = super().subject(request, object_type, pk)
        if error is None:
            self.tab = DeviceInterfaceTableView() if object_type == "device" else VMInterfaceTableView()
            self.tab.setup(request, pk=obj.pk)
            self.tab.rebind_api_for_server(server_key)
            self.bound = (request, obj, server_key, snapshot)
        return obj, server_key, snapshot, error

    def read_snapshot(self, request, obj, server_key):
        """Return the stored snapshot, as the tab reads it: only for a user who may view its source owner."""
        return source_cache.read(obj, INTERFACE_DRAFT.resource, server_key, user=request.user)

    def rows(self, entries):
        """Return the :class:`_Rows` of the tab with the choices of the draft *entries*."""
        request, obj, server_key, _snapshot = self.bound
        return _Rows(request, obj, server_key, self.tab.draft_rows(*self.bound, entries))


class _InterfaceCommandView(_InterfaceDraftView, DraftCommandView):
    """
    A command on the user's draft of the Interfaces tab.

    The page states the tokens that it shows: the token of a row that the command takes along is its approval.
    """

    # Whether the page states the token of every shown row that offers an operation.
    states_every_row = True

    def dispatch(self, request, *args, **kwargs):
        """Answer a refusal for the user as text, which the page shows, and a conflict so that the page reads the tab."""
        try:
            return super().dispatch(request, *args, **kwargs)
        except DraftConflict:
            return self.conflict()
        except _CommandRefusal as refusal:
            return HttpResponse(refusal.text, status=refusal.status, content_type="text/plain")

    def change(self, request, entries, shown):
        """Return the :class:`_Change` of the draft *entries*, a dict of its own; *shown* holds the shown row keys."""
        raise NotImplementedError

    def post(self, request, object_type, pk, **_kwargs):
        """Apply the command to the draft and the revision that it names, and take the required rows."""
        _obj, _server_key, _snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        version = self.draft_version(request.POST)
        shown = self.shown(request)
        tokens = self._shown_tokens(request)
        draft = self.draft(*self.bound)
        if draft is None or version != (draft.draft_id, draft.revision):
            return self.conflict()
        change = self.change(request, draft.entries(), shown)
        rows = self.rows(change.entries)
        entries = self._reapproved(change, rows)
        auto_select = draft.auto_select if change.auto_select is None else change.auto_select

        def evidence(row_key):
            if rows.operation(row_key) is None:
                return None
            # The page shows this row, so only the token that it shows approves it.
            return (tokens.get(row_key) if row_key in shown else rows.token(row_key),)

        entries = with_required_rows(
            entries,
            rows.requirements,
            auto_select=auto_select,
            live=rows.live(entries),
            evidence=evidence,
            picked=change.picked,
        )
        draft.write(*version, entries, auto_select=auto_select)
        return self.answer(draft, rows, shown, self._changed_rows(rows, shown, tokens) | set(change.rows))

    def answer(self, draft, rows, shown, changed):
        """
        Return the state that the command left, for a page that shows the rows *shown*.

        ``checked`` names the shown rows that the page shows as selected, ``refused`` the other selected ones, ``read``
        the rows whose cells changed, and ``hidden_refused`` the names of the refused rows that the page does not show.
        """
        entries = draft.entries()
        refused = rows.refused(entries).keys()
        body = {
            "checked": sorted(rows.picked(entries) & shown),
            "refused": sorted(refused & shown),
            "read": sorted(changed & shown),
            "hidden_refused": row_labels(rows.computed, refused - shown),
        }
        return self.acknowledge(draft, shown, body=body)

    def _shown_tokens(self, request):
        """Return the usable tokens of the shown rows that the page states, by row key."""
        try:
            stated = json.loads(request.POST.get("tokens"))
        except (TypeError, ValueError):
            stated = None
        if not isinstance(stated, dict):
            raise BadRequest("The command states no tokens of the shown rows.")
        return {key: token for key, token in stated.items() if self._signed(token, key) is not None}

    def _signed(self, token, row_key):
        """Return the operation that *token* signs for the row, or None for a token that approves nothing."""
        request, obj, server_key, _snapshot = self.bound
        operation = INTERFACE_DRAFT.authentic_operation(request, obj, server_key, token)
        return operation if operation is not None and INTERFACE_DRAFT.operation_key(operation) == row_key else None

    def _changed_rows(self, rows, shown, tokens):
        """Return the shown rows that offer another operation than the one that the page shows."""
        if not self.states_every_row:
            return set()
        return {
            key for key in shown if (self._signed(tokens[key], key) if key in tokens else None) != rows.operation(key)
        }

    @staticmethod
    def _reapproved(change, rows):
        """Return the entries of *change*; a kept row gets the token of its new operation."""
        entries = dict(change.entries)
        live = rows.live({key: entries[key] for key in change.kept})
        for key in change.kept - live:
            if rows.operation(key) is not None:
                entries[key] = replace(entries[key], evidence=rows.token(key))
        return entries


class InterfaceSelectionView(_InterfaceCommandView):
    """Set the absolute selection state of interface rows in the user's draft; the page's unload beacon posts here too."""

    # It states the tokens of the rows that it takes along.
    states_every_row = False

    def row_evidence(self, request, obj, server_key, row_key, token):
        """Return None for a row that the page shows without a token: the user picks it for a choice, and approves nothing."""
        return None if token is None else super().row_evidence(request, obj, server_key, row_key, token)

    def change(self, request, entries, shown):
        """Select the rows with their tokens, or clear them: a row that no selected row requires is only not selected."""
        _request, obj, server_key, _snapshot = self.bound
        assignments = self.posted_assignments(request, obj, server_key)
        for key, assignment in assignments.items():
            intent = Intent.ON if assignment.intent is Intent.ON else Intent.OFF
            entries[key] = entries.get(key, NO_ENTRY).with_intent(intent, assignment.evidence)
        return _Change(entries, picked={key for key, value in assignments.items() if value.intent is Intent.ON})


class InterfaceClearView(_InterfaceCommandView):
    """Clear the selection of the interface rows that the page does not show."""

    def change(self, request, entries, shown):
        """Clear each row outside *shown*; a row that no shown row requires is then only not selected."""
        # Also a row without an entry, which the shown rows could take now.
        for key in (entries.keys() | self.rows(entries).offered.keys()) - shown:
            entries[key] = entries.get(key, NO_ENTRY).with_intent(Intent.OFF)
        return _Change(entries)


class InterfaceOptionView(_InterfaceCommandView):
    """Switch "Auto-select related interfaces" of the draft; the page saves the user's preference itself."""

    def change(self, request, entries, shown):
        """Set the option from ``auto_select``: ``on`` or ``off``."""
        value = request.POST.get("auto_select")
        if value not in ("on", "off"):
            raise BadRequest("The option is on or off.")
        return _Change(entries, auto_select=value == "on")


class _MemberChoiceMixin:
    """Read the Virtual Chassis member that a command names."""

    def members(self):
        """Return the members that the user can choose for a row of this tab."""
        _request, obj, _server_key, _snapshot = self.bound
        if getattr(obj, "virtual_chassis", None) is None:
            raise _CommandRefusal("This device is in no Virtual Chassis.", status=404)
        return self.tab.sync_view_scope(obj).chassis.visible

    def member(self, value):
        """Return the choice value of a posted member. A hidden and a missing member give the same answer."""
        pk = coerce_model_pk(value)
        if pk is None or pk not in {member.pk for member in self.members()}:
            raise _CommandRefusal("The Virtual Chassis member is not available. Refresh the page.", status=404)
        return str(pk)


class InterfaceChoiceView(_MemberChoiceMixin, _InterfaceCommandView):
    """Store the Virtual Chassis member that the user chose for one row; the user approves the row again."""

    def change(self, request, entries, shown):
        """Store the member ``value`` for the row ``row``."""
        row_key = self.canonical_row_key(request.POST.get("row"))
        member = self.member(request.POST.get("value"))
        self.rows(entries).row(row_key)
        entry = _with_choice(entries.get(row_key, NO_ENTRY), MEMBER_CHOICE, member)
        entries[row_key] = replace(entry, evidence=None)
        return _Change(entries, rows={row_key})


class _DialogCommandView(_InterfaceCommandView):
    """A command that a dialog saves: its answer closes the dialog, and the page reads the tab again."""

    def answer(self, draft, rows, shown, changed):
        """Return the revision that the command left."""
        return self.acknowledge(draft, shown, results_stale(closes_dialog=True))

    def dialog(self, request, template, context):
        """Render a dialog that posts to this command."""
        _request, obj, server_key, _snapshot = self.bound
        context = {"object": obj, "server_key": server_key, "save_url": request.get_full_path(), **context}
        response = render(request, template, context)
        response["Cache-Control"] = "no-store"
        return response


class InterfaceMembersView(_MemberChoiceMixin, _DialogCommandView):
    """Set one Virtual Chassis member for every selected row, on this page and on every other."""

    def get(self, request, object_type, pk):
        """Render the dialog."""
        *_subject, error = self.subject(request, object_type, pk)
        return error or self.dialog(
            request, "netbox_librenms_plugin/htmx/interface_members.html", {"members": self.members()}
        )

    def change(self, request, entries, shown):
        """Store the member for the selection that the dialog was opened for; a submit writes these rows after it."""
        member = self.member(request.POST.get("member"))
        rows = self.rows(entries)
        picked = rows.picked(entries)
        # The digest of the page counts these rows also after a read, so only the user can end this.
        if unapproved := hidden_selection(entries, shown) - picked:
            names = row_labels(rows.computed, unapproved)
            # The page cuts a long text, so the names go last.
            raise _CommandRefusal(
                f"Selected interfaces that this page does not show changed after the selection ({len(names)}). Clear the "
                "hidden selection or select them again, then open the dialog again. "
                f"Changed: {', '.join(names[:_MAX_NAMES])}{', ...' if len(names) > _MAX_NAMES else '.'}"
            )
        # The page can show another selection at the same revision: lost input, or a row that changed since.
        if not self.draft_tab.disclosure(request.POST).names(entries, picked):
            raise DraftConflict("The dialog was opened for another selection.")
        if not picked:
            raise _CommandRefusal("No selected interface can take the member. Select the interfaces again.")
        for key in picked:
            entries[key] = _with_choice(entries[key], MEMBER_CHOICE, member)
        return _Change(entries, kept=picked)


class InterfaceVLANsView(_DialogCommandView):
    """The VLAN scopes of one row: the dialog, the preview of one VID, and the save for the row or for every row."""

    def get(self, request, object_type, pk, row_key):
        """Render the dialog, or with ``vid`` only the line of this VID with the scope that the user chose now."""
        _obj, _server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        if snapshot is None:
            raise Http404("The snapshot is not available.")
        # The user can have a draft of another scope now: the dialog shows no choices then, and its save conflicts.
        draft = self.draft(*self.bound)
        entries = draft.entries() if draft is not None else {}
        row = self.rows(entries).row(self.canonical_row_key(row_key))
        plan = row["plan"]
        if plan.owner_withheld:
            raise Http404("No current interface row has this key.")
        choices = dict(interface_choices(entries).vlans.get(plan.port_id, {}))
        vid = request.GET.get("vid")
        if vid is not None:
            choices.update(self._posted_scopes(request.GET, row))
        owner = plan.owner or self.bound[1]
        scope = self.tab.interface_vlan_scopes([owner], request.user)[owner.pk]
        lines = vlan_lines(port_vlans(row, choices, scope), scope.groups, plan.interface)
        if vid is not None:
            uses = [use for line in lines if str(line["vid"]) == vid for use in line["uses"]]
            return self.dialog(request, "netbox_librenms_plugin/htmx/interface_vlan_line.html", {"uses": uses})
        context = {"label": plan.label, "lines": lines, "scopes": scope_options(scope.groups)}
        return self.dialog(request, "netbox_librenms_plugin/htmx/interface_vlans.html", context)

    @staticmethod
    def _posted_scopes(data, row):
        """
        Return the scope choice of each VID of *row* that the dialog posts, by VID.

        Raises:
            _CommandRefusal: A value names no VLAN scope that the row offers.

        """
        plan, chosen = row["plan"], {}
        offered = {GLOBAL, *(scope_choice(group.pk) for group in plan.vlan_groups)}
        for vid in {outcome.vid for outcome in plan.vlans.outcomes}:
            # An empty value is a VID with several matching groups that the user left as it is.
            if value := data.get(f"vlan_{vid}"):
                if value not in offered:
                    raise _CommandRefusal(
                        f"The VLAN group of VLAN {vid} is not available. Close the dialog and open it again."
                    )
                chosen[vid] = value
        return chosen

    def change(self, request, entries, shown):
        """
        Store each scope that differs from the one that a row shows.

        Without ``apply_to_all`` only this row changes, and the user approves it again. With it, a scope goes to
        every row of the tab that has the VID and whose owner has the group; the selected rows stay approved.
        """
        rows = self.rows(entries)
        row = rows.row(self.canonical_row_key(self.kwargs["row_key"]))
        chosen = self._posted_scopes(request.POST, row)
        everywhere = request.POST.get("apply_to_all") == "on"
        kept = rows.live(entries) if everywhere else set()
        for target in rows.computed["table_rows"] if everywhere else [row]:
            if target["row_key"] is None or not (scopes := self._new_scopes(target["plan"], chosen)):
                continue
            entry = entries.get(target["row_key"], NO_ENTRY)
            entry = _with_choice(entry, VLANS_CHOICE, {**entry.choices.get(VLANS_CHOICE, {}), **scopes})
            entries[target["row_key"]] = entry if everywhere else replace(entry, evidence=None)
        return _Change(entries, kept=kept)

    @staticmethod
    def _new_scopes(plan, chosen):
        """Return the *chosen* scopes that a row can take and does not show yet, by VID as text."""
        offered = {None, *(group.pk for group in plan.vlan_groups)}
        return {
            str(outcome.vid): chosen[outcome.vid]
            for outcome in plan.vlans.outcomes
            if chosen.get(outcome.vid) not in (None, outcome.resolution.scope)
            and choice_group(chosen[outcome.vid]) in offered
        }


class InterfaceRowView(_InterfaceDraftView, DraftRowView):
    """Answer one interface row as the tab's table renders it, for the page's row read."""

    def row_html(self, request, obj, server_key, snapshot, draft, row_key):
        """Return the ``<tr>`` of the row, also when a filter or the page leaves it out, or None."""
        return self.tab.row_html(request, obj, server_key, snapshot, draft, row_key)


class _InterfaceDialogView(_InterfaceDraftView, DraftView):
    """Render a dialog that only informs about the rows of the tab, with the choices of the draft."""

    template_name = None

    def get(self, request, object_type, pk):
        """Render the dialog."""
        obj, server_key, snapshot, error = self.subject(request, object_type, pk)
        if error:
            return error
        require_available_snapshot(request, obj, server_key, SyncTab.INTERFACES)
        if snapshot is None:
            # The snapshot belongs to a chassis master that the user may not view.
            raise Http404("The snapshot is not available.")
        rows = self.tab.draft_rows(*self.bound, self.draft_tab.peek(*self.bound).entries())
        self.tab.partial_template_name = self.template_name
        context = {"interface_sync": {**rows, "object": obj, "server_key": server_key}}
        response = self.tab.render_sync_partial(request, obj, server_key, context)
        # Per-viewer state.
        response["Cache-Control"] = "no-store"
        return response


class NetBoxOnlyInterfacesView(_InterfaceDialogView):
    """
    Render the dialog of the interfaces that exist only in NetBox.

    A device can have thousands of these, so the tab leaves them out until the dialog asks.
    """

    template_name = "netbox_librenms_plugin/htmx/netbox_only_interfaces.html"


class InterfaceDiagnosticsView(_InterfaceDialogView):
    """Render the dialog that tells what the port_stack data held and what each rule made of it."""

    template_name = "netbox_librenms_plugin/htmx/relationship_diagnostics.html"
