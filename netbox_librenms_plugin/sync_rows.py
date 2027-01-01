"""
The one row renderer of the converted sync tabs, and the selection draft each of their rows reads.

A converted tab builds its table from the whole assessed snapshot and the user's selection draft. The tab
render and the row read call the same builder, and both render the rows through ``ROWS_TEMPLATE``, so a
row read answers the row exactly as the table shows it. The eligibility, the checkbox state and the
evidence of each row are computed at every render from the draft and the current assessment, never stored.
A row's evidence is the confirmation-intent token of the operation that the row offers: the draft keeps
the token the user checked, and the submit verifies it against the current rows. ``DraftTab`` holds what
differs between the tabs.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace

from dcim.models import Interface
from django.core.exceptions import BadRequest
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django_tables2.utils import AttributeDict

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin import source_cache
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.assessment.ip_addresses import (
    IPRowSync,
    apply_vrf_choices,
    assess,
    offer_ip_rows,
    shown_vrf_id,
    vrf_address_ids,
)
from netbox_librenms_plugin.selection_draft import (
    Assignment,
    DraftConflict,
    Intent,
    SelectionDraft,
    hidden_selection,
)
from netbox_librenms_plugin.sync_cache import SyncTab
from netbox_librenms_plugin.sync_filters import filter_sync_table, selection_scope
from netbox_librenms_plugin.sync_query import SyncQuery
from netbox_librenms_plugin.sync_view_scope import SyncViewScope, parse_vrf_id
from netbox_librenms_plugin.tables.ipaddresses import IPAddressTable
from netbox_librenms_plugin.utils import get_interface_name_field, normalize_ip_sync_row_id, resolve_set_primary_ip

# The draft choice that holds a row's VRF: "" is Global, else the VRF pk.
VRF_CHOICE = "vrf"
ROWS_TEMPLATE = "netbox_librenms_plugin/inc/sync_table_rows.html"
# The path that a submit names for a row that offers no operation now.
ROW_UNAVAILABLE = "row.unavailable"
# The header of every draft command answer: the draft revision after the command.
REVISION_HEADER = "X-Draft-Revision"
# The header of every draft command answer: the number of selected rows that the page does not show.
HIDDEN_HEADER = "X-Draft-Hidden"
# The header that says which rows these are, as a digest: a submit sends it back.
HIDDEN_ROWS_HEADER = "X-Draft-Hidden-Rows"
# The HX-Trigger events that tell the page's draft writer to read one row, or the tab's results, again.
ROW_STALE_EVENT = "lnms-row-stale"
RESULTS_STALE_EVENT = "lnms-results-stale"


@dataclass(frozen=True)
class RowVerification:
    """The outcome of verifying selected row tokens: the approved operations, and what refused."""

    # The verified operation of each approved row, by row key.
    approved: dict
    # Each refused group: its row keys and the changed facts (``confirmation_intent`` paths).
    stale: tuple = ()
    # The tokens that refused before any comparison: invalid, expired, foreign or missing.
    invalid: int = 0


def hidden_digest(row_keys):
    """Return an opaque digest of the *row_keys* of the selected rows that a page does not show."""
    value = json.dumps(sorted(row_keys))
    return salted_hmac("netbox_librenms_plugin.hidden_rows", value, algorithm="sha256").hexdigest()


@dataclass(frozen=True)
class Disclosure:
    """What the page of a bulk submit showed: its rows, the rows it showed as selected, and which ones it counted as hidden."""

    shown: frozenset
    checked: frozenset
    # The digest of the hidden selected rows, from :func:`hidden_digest`.
    hidden_rows: str

    def covers(self, entries, live):
        """
        Return whether the page disclosed every row that the submit would write.

        Args:
            entries (Mapping[str, Entry]): The claimed draft entries.
            live (Iterable[str]): The keys of the selected rows that the submit would write.

        """
        shown_live = {key for key in live if key in self.shown}
        hidden = hidden_selection(entries, self.shown)
        return shown_live <= self.checked and (not hidden or hidden_digest(hidden) == self.hidden_rows)

    def names(self, entries, row_keys):
        """
        Return whether *row_keys* are exactly the rows that the page showed or counted as selected.

        Args:
            entries (Mapping[str, Entry]): The draft entries.
            row_keys (Set[str]): The keys of the rows that a command would change.

        """
        hidden = hidden_selection(entries, self.shown)
        return hidden_digest(hidden) == self.hidden_rows and row_keys == self.checked | hidden


@dataclass(frozen=True)
class DraftTab:
    """One sync tab that keeps its selection in the user's draft: what the shared draft code must know of it."""

    tab: SyncTab
    # The draft key names the subject's model, so a device and a virtual machine can share one variant.
    variant: str
    # The snapshot resource of the rows.
    resource: Resource
    # The row operations that the draft commands and the submits of the tab accept.
    policy: intent.RoutePolicy
    # Returns whether a posted value is a canonical row key.
    is_row_key: Callable[[object], bool]
    # Returns the row key of a row operation.
    operation_key: Callable[[object], str]
    # The field of an assessed row that holds its row key, or None for a row without an identity.
    key_field: str
    # Returns the name of a row in a message, by its row key.
    row_label: Callable[[str], str]
    # The route name of each draft command, by the table attribute that carries its URL.
    command_routes: dict[str, str]
    # The route name of the row read.
    row_route: str
    # Returns the stored auto-select preference of the request user; None for a tab whose rows require no other row.
    auto_select: Callable | None = None

    def _identity(self, request, obj, server_key, snapshot):
        scope = selection_scope(request, obj, server_key, self.tab.value)
        return (request.user, obj, self.tab, self.variant, server_key, scope, snapshot.snapshot_id)

    def _published_generation(self, obj, server_key):
        snapshot = source_cache.read(obj, self.resource, server_key)
        return snapshot.snapshot_id if snapshot is not None else None

    def open(self, request, obj, server_key, snapshot):
        """Return the request user's draft for a presentation of the snapshot; only the published snapshot starts one."""
        return SelectionDraft.open(
            *self._identity(request, obj, server_key, snapshot),
            published=lambda: self._published_generation(obj, server_key),
            auto_select=self.auto_select is not None and self.auto_select(request),
        )

    def peek(self, request, obj, server_key, snapshot):
        """Return the request user's draft for a read of a part of the tab, or an empty one that is never stored."""
        # No published generation: `open` starts no draft then.
        return SelectionDraft.open(
            *self._identity(request, obj, server_key, snapshot),
            published=lambda: None,
            auto_select=self.auto_select is not None and self.auto_select(request),
        )

    def find(self, request, obj, server_key, snapshot):
        """Return the request user's stored draft of the snapshot that a command read, or None."""
        return SelectionDraft.find(*self._identity(request, obj, server_key, snapshot))

    def authentic_operation(self, request, obj, server_key, token):
        """
        Return the row operation that *token* signs for this user, subject and server, or None.

        A selection approves no write, so it compares no state: ``confirmation_intent.verify`` checks only the
        token itself (authentic, not expired, of this context), and the submit verifies the state.
        """
        context = intent.context_for(request.user, obj, server_key)
        if context is None or not isinstance(token, str) or not token:
            return None
        verification = intent.verify(
            [token],
            policy=self.policy,
            context=context,
            rebuild=lambda approved: [(operation, operation) for operation in approved],
        )
        verified = [
            offer.operation
            for result in verification.results
            if isinstance(result, intent.Verified)
            for offer in result.members
        ]
        return verified[0] if len(verified) == 1 else None

    def offered(self, rows):
        """
        Return the operation that each assessed row offers now, or None, by row key.

        A row that offers one only after a choice of the user has ``confirmation_intent.Unavailable`` instead.
        """
        return {row[self.key_field]: row.get("operation") for row in rows if row[self.key_field] is not None}

    def verify_tokens(self, request, obj, server_key, tokens, offered):
        """
        Verify *tokens* against the operations that the rows offer now.

        ``confirmation_intent.verify`` authenticates each token for this user, subject and server, and
        compares its operation with the one that the row offers now. A token whose row is gone, changed or
        refused, and an expired or foreign token, approve nothing; the writer checks again under its locks.

        Args:
            request (HttpRequest): The request; its user is the actor.
            obj (Device | VirtualMachine): The subject of the sync page.
            server_key (str): The LibreNMS server of the tab.
            tokens (Iterable[str]): The tokens of the selected rows.
            offered (dict): What each row offers now, from :meth:`offered`.

        Returns:
            RowVerification: The approved operations by row key, and the refusals.

        """
        context = intent.context_for(request.user, obj, server_key)
        tokens = [token for token in tokens if token]
        if context is None or not tokens:
            return RowVerification({})

        def rebuild(approved):
            return [
                (operation, offered.get(self.operation_key(operation)) or intent.Unavailable(ROW_UNAVAILABLE))
                for operation in approved
            ]

        verification = intent.verify(tokens, policy=self.policy, context=context, rebuild=rebuild)
        approved, stale, invalid = {}, [], 0
        for result in verification.results:
            if isinstance(result, intent.Verified):
                approved.update((self.operation_key(offer.operation), offer.operation) for offer in result.members)
            elif result.members:
                stale.append((tuple(self.operation_key(operation) for operation in result.members), result.paths))
            else:
                invalid += 1
        return RowVerification(approved, tuple(stale), invalid)

    def selection_problem(self, request, obj, server_key, entry, operation):
        """
        Return why a selected draft entry cannot be submitted as approved, or None when it can.

        The submit verifies the token in the same way, so the tab shows a row as selected only while the submit
        takes it.

        Args:
            request (HttpRequest): The request; its user is the actor.
            obj (Device | VirtualMachine): The subject of the sync page.
            server_key (str): The LibreNMS server of the tab.
            entry (Entry): The draft entry of a selected row.
            operation (object): The operation that the row offers now, or None.

        Returns:
            str | None: ``"pending"`` when the entry approves no evidence, ``"expired"`` when its token is too old,
                ``"changed"`` when its token signs another operation than the one the row offers, ``"incomplete"``
                when the row offers one only after a choice of the user, ``"withdrawn"`` when it offers none.

        """
        if operation is None:
            return "withdrawn"
        if isinstance(operation, intent.Unavailable):
            return "incomplete"
        if entry.evidence is None:
            return "pending"
        signed = self.authentic_operation(request, obj, server_key, entry.evidence)
        if signed is None:
            return "expired"
        return None if signed == operation else "changed"

    def refused_rows(self, request, obj, server_key, entries, offered):
        """
        Return the :meth:`selection_problem` of each selected row of *entries* that the user must select again or clear.

        An incomplete row is none of them: the user picked it, and only its choice is missing.
        """
        problems = {
            key: self.selection_problem(request, obj, server_key, entry, offered.get(key))
            for key, entry in entries.items()
            if entry.is_selected
        }
        return {key: problem for key, problem in problems.items() if problem not in (None, "incomplete")}

    def row_url(self, query, obj, server_key, row_key):
        """Return the row read URL of one row: the page query and the server on the row route."""
        path = reverse(
            f"plugins:netbox_librenms_plugin:{self.row_route}",
            kwargs={"object_type": obj._meta.model_name, "pk": obj.pk, "row_key": row_key},
        )
        return query.url(path, {"server_key": server_key})

    def row_keys(self, raw):
        """
        Return the row keys that a page states as a JSON list.

        Raises:
            ValueError: *raw* is not a JSON list of canonical row keys.

        """
        keys = json.loads(raw) if isinstance(raw, str) else None
        if not isinstance(keys, list) or not all(isinstance(key, str) and self.is_row_key(key) for key in keys):
            raise ValueError("The request states no list of row keys.")
        return frozenset(keys)

    def disclosure(self, data):
        """
        Return the :class:`Disclosure` that a submit posts.

        Raises:
            BadRequest: The submit does not state what its page shows.

        """
        try:
            return Disclosure(self.row_keys(data["shown"]), self.row_keys(data["checked"]), data["hidden_rows"])
        except (KeyError, ValueError):
            raise BadRequest("A submit states the rows that its page shows.") from None

    def show_selection(self, request, obj, server_key, rows, entries):
        """Add to each assessed row its checkbox state, its selection problem and its row read URL."""
        query = SyncQuery.from_request(request)
        for row in rows:
            key = row[self.key_field]
            entry = entries.get(key)
            on = entry is not None and entry.is_selected
            problem = self.selection_problem(request, obj, server_key, entry, row["operation"]) if on else None
            # An incomplete row stays picked, and its own cells say which choice is missing.
            row["selection_problem"] = None if problem == "incomplete" else problem
            row["selected"] = on and row["selection_problem"] is None
            row["row_read_url"] = self.row_url(query, obj, server_key, key) if key else ""

    def bind(self, table, request, obj, server_key, draft, filters):
        """
        Give *table* the *draft* it shows and the URLs of the draft commands, for the page's draft writer.

        Args:
            table (Table): The configured table of the tab.
            request (HttpRequest): The request; its query goes into the command URLs.
            obj (Device | VirtualMachine): The subject of the sync page.
            server_key (str): The LibreNMS server of the tab.
            draft (SelectionDraft): The draft the table shows.
            filters (SyncFilters): The filters of the table; with an invalid filter the page shows no row.

        """
        query = SyncQuery.from_request(request)
        kwargs = {"object_type": obj._meta.model_name, "pk": obj.pk}
        for attribute, name in self.command_routes.items():
            path = reverse(f"plugins:netbox_librenms_plugin:{name}", kwargs=kwargs)
            table.attrs[attribute] = query.url(path, {"server_key": server_key})
        if self.auto_select is not None:
            # The page's draft writer then states the tokens that the page shows.
            table.attrs["data-draft-requires"] = "true"
        table.attrs["data-draft-id"] = draft.draft_id
        table.attrs["data-draft-revision"] = str(draft.revision)
        page = table.page.object_list if filters.is_valid else ()
        hidden = draft.hidden({bound.record[self.key_field] for bound in page})
        table.attrs["data-draft-hidden"] = str(len(hidden))
        table.attrs["data-draft-hidden-rows"] = hidden_digest(hidden)


def draft_context(table, draft):
    """
    Return the template context of the draft that a bound *table* shows.

    Args:
        table (Table): The table that ``DraftTab.bind`` bound.
        draft (SelectionDraft): The draft that the table shows.

    """
    return {
        # The page then says that the selection is gone, until the user's first command.
        "selection_cleared": draft.cleared,
        # The number of selected rows that the page does not show, which the submit takes too.
        "hidden_selected": int(table.attrs["data-draft-hidden"]),
        # The draft of the table without the table, for a page that shows no row (an invalid filter).
        "draft_attrs": AttributeDict({name: value for name, value in table.attrs.items() if name.startswith("data-")}),
    }


def signed_operation(token, policy):
    """
    Return the row operation that an authentic token signs under *policy*, or None.

    It checks neither the token's context nor current state, so it approves no write: the submit verifies.
    """
    operations = intent.signed_operations([token], policy=policy) if isinstance(token, str) else ()
    return operations[0] if len(operations) == 1 else None


def _is_ip_row_key(value):
    """Return whether *value* is the canonical ID of an IP row."""
    try:
        return normalize_ip_sync_row_id(value) == value
    except ValueError:
        return False


IP_DRAFT = DraftTab(
    tab=SyncTab.IP_ADDRESSES,
    variant="ipaddresses",
    resource=Resource.IP_ADDRESSES,
    policy=intent.RoutePolicy(frozenset({(intent.Resource.IP_ADDRESS, IPRowSync.ACTION, intent.Role.PRIMARY)})),
    is_row_key=_is_ip_row_key,
    operation_key=lambda operation: operation.identity.row,
    key_field="row_id",
    row_label=lambda key: f"IP address {key.partition('@')[0]}",
    command_routes={
        "data-selection-url": "ip_selection",
        "data-choice-url": "ip_selection_choice",
        "data-clear-url": "ip_selection_clear",
        "data-management-url": "ip_selection_management",
    },
    row_route="ip_row",
)


def read_ip_assessment(request, obj, snapshot, server_key, vrf_choices=None):
    """
    Assess the snapshot for the request user, decide each chosen row in its VRF, and add the URLs the web readers show.

    Args:
        request (HttpRequest): The request; its user and its name field decide the rows.
        obj (Device | VirtualMachine): The subject of the sync page.
        snapshot (SourceSnapshot): The stored IP snapshot.
        server_key (str): The LibreNMS server of the snapshot.
        vrf_choices (dict[str, int | None] | None): The chosen VRF pk of each row ID; None is Global.

    Returns:
        IPAssessment: The assessment; each row with its URLs and the pk of its NetBox interface.

    """
    result = assess(
        snapshot, subject=obj, actor=request.user, interface_name_field=get_interface_name_field(request, obj)
    )
    rows = result.rows
    if vrf_choices:
        rows = apply_vrf_choices(rows, vrf_choices, SyncViewScope.for_request(request.user, obj, server_key))
    create_vrf_url = reverse(
        "plugins:netbox_librenms_plugin:create_ip_row_vrf",
        kwargs={"object_type": obj._meta.model_name, "pk": obj.pk},
    )
    for row in rows:
        row["device_url"] = obj.get_absolute_url()
        if ip := row.pop("netbox_ip", None):
            row["ip_url"] = ip.get_absolute_url()
        # The addresses in the VRF that the row shows: the ones that the writer acts on.
        row["vrf_address_ids"] = vrf_address_ids(row.pop("netbox_addresses", ()), shown_vrf_id(row))
        if interface := row.pop("netbox_interface", None):
            row["interface_url"] = interface.get_absolute_url()
            row["interface_id"] = interface.pk
        elif taken := row.get("taken_interface_id"):
            # Only the interface cell links it: the sync takes it only when it may create missing interfaces.
            row["taken_interface_url"] = Interface(pk=taken).get_absolute_url()
        if row.get("can_create_vrf"):
            row["vrf_create_url"] = create_vrf_url
    return replace(result, rows=rows)


def draft_vrf_choices(entries):
    """Return the chosen VRF pk of each row of the draft *entries*; None is Global."""
    return {
        row_key: parse_vrf_id(entry.choices[VRF_CHOICE])
        for row_key, entry in entries.items()
        if VRF_CHOICE in entry.choices
    }


def ip_rows(request, obj, server_key, snapshot, entries):
    """
    Return the assessment with the VRF choices of the draft *entries*; each row with its operation and its token.

    ``operation`` is the :class:`IPRowSync` that selecting the row approves, or None when the row offers
    none; ``evidence_token`` is its confirmation-intent token for this user, subject and server, or "".
    """
    assessment = read_ip_assessment(request, obj, snapshot, server_key, draft_vrf_choices(entries))
    offer_ip_rows(assessment.rows, intent.context_for(request.user, obj, server_key))
    return assessment


def selectable(row):
    """Return whether the user can select the row: it offers an operation."""
    return row.get("operation") is not None


def management_assignments(rows, selected, shown_evidence):
    """
    Return the assignments that select, or clear, the management rows that Set Primary IP takes.

    A selection approves only the evidence that the page showed for the row (*shown_evidence*, by row key).
    A management row without it is selected with no evidence, so the submit refuses it until the user
    selects the row.
    """
    if not selected:
        return {row["row_id"]: Assignment(Intent.NONE) for row in rows if row.get("is_mgmt_ip") and row["row_id"]}
    return {
        row["row_id"]: Assignment(Intent.ON, shown_evidence.get(row["row_id"]))
        for row in rows
        if row.get("is_mgmt_ip") and selectable(row)
    }


def seed_management_rows(request, assessment, draft):
    """
    Select the management rows in a new draft while Set Primary IP is on, once per draft.

    Returns:
        bool: False when another request changed the new draft first; the caller opens the draft again.

    """
    if draft.revision or not resolve_set_primary_ip(request):
        return True
    # This request renders the tab, so it shows the tokens of these rows (in the table, for an off-page row).
    shown = {row["row_id"]: row["evidence_token"] or None for row in assessment.rows}
    try:
        draft.seed(management_assignments(assessment.rows, True, shown))
    except DraftConflict:
        return False
    return True


def _show_selection(request, obj, server_key, rows, entries):
    """Add to each row its checkbox state, its evidence token, its row read URL and its Create VRF action."""
    query = SyncQuery.from_request(request)
    for row in rows:
        if row.get("vrf_create_url"):
            row["vrf_create_action"] = query.url(row["vrf_create_url"], {"server_key": server_key})
    IP_DRAFT.show_selection(request, obj, server_key, rows, entries)


def ip_table(request, obj, server_key, assessment, draft):
    """
    Return the IP tab's table of the whole snapshot, as the draft selects it.

    Args:
        request (HttpRequest): The request; its query holds the filters, the page and the sort.
        obj (Device | VirtualMachine): The subject of the sync page.
        server_key (str): The LibreNMS server of the snapshot.
        assessment (IPAssessment): The rows of :func:`ip_rows` for the draft's entries.
        draft (SelectionDraft): The draft the rows show.

    Returns:
        tuple[IPAddressTable, SyncFilters, int | None]: The table, its filters, and the row count before them.

    """
    _show_selection(request, obj, server_key, assessment.rows, draft.entries())
    table, filters, filtered_from = filter_sync_table(request, assessment.rows, IPAddressTable)
    # Set Primary IP approves only these tokens, also of a management row that no page of the table shows.
    table.attrs["data-management-evidence"] = json.dumps(
        {row["row_id"]: row["evidence_token"] for row in assessment.rows if row.get("is_mgmt_ip") and selectable(row)}
    )
    table.configure(request)
    IP_DRAFT.bind(table, request, obj, server_key, draft, filters)
    return table, filters, filtered_from


def ip_row_html(request, obj, server_key, snapshot, draft, row_key):
    """
    Return the ``<tr>`` of one IP row as the tab's table renders it, or None when no current row has *row_key*.

    The row is assessed with the whole snapshot and the draft, as in the tab.
    """
    entries = draft.entries()
    assessment = ip_rows(request, obj, server_key, snapshot, entries)
    row = next((row for row in assessment.rows if row["row_id"] == row_key), None)
    if row is None:
        return None
    _show_selection(request, obj, server_key, [row], entries)
    table = IPAddressTable([row])
    table.configure(request)
    return render_to_string(ROWS_TEMPLATE, {"rows": table.rows}, request=request)
