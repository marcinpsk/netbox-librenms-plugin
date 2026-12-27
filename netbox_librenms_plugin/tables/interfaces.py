import copy
import json as json_module
from typing import Callable, NamedTuple

import django_tables2 as tables
from django.urls import reverse
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from netbox.tables.columns import BooleanColumn, ToggleColumn
from utilities.templatetags.helpers import humanize_speed

from netbox_librenms_plugin.assessment.interfaces import link_writes
from netbox_librenms_plugin.assessment.vlans import VLANState, choice_group, scope_choice
from netbox_librenms_plugin.constants import NAME_OWNER_STALE, OOB_INVENTORY_SOURCE
from netbox_librenms_plugin.interface_diff import (
    ABSENT,
    BLOCKED_ROW_STATES,
    DIFFERS,
    MATCHES,
    NOT_SYNCED,
    ROW_ABSENT,
    ROW_AMBIGUOUS,
    ROW_DIFFERS,
    ROW_IGNORED,
    ROW_IN_SYNC,
    ROW_INCOMPLETE,
    ROW_OWNER_UNRESOLVED,
    blocked_row_state,
    interface_enabled_from_port,
    row_sync_state,
    vlan_css_class,
)
from netbox_librenms_plugin.interface_rules import RuleDecisionKind, decision_reason, rule_names
from netbox_librenms_plugin.server_mappings import read_mapping
from netbox_librenms_plugin.constants import MATCHING, MISMATCHED, NOT_IN_NETBOX
from netbox_librenms_plugin.sync_filters import EMPTY_CELL_VALUES, FilterColumn, FilterSpec, cell_text
from netbox_librenms_plugin.sync_query import SyncQuery
from netbox_librenms_plugin.utils import (
    SYNC_TABLE_HEADER_ATTRS,
    convert_speed_to_kbps,
    format_mac_address,
    get_interface_name_field,
    interface_sync_options_menu,
    note_icon,
    paginate_sync_table,
    VC_MEMBER_PLACEHOLDER,
    render_vc_member_options,
    selected_vc_member,
)

# (colour, mdi icon, full status text) per relationship sync status. Colour + icon read at a
# glance; the text is the badge tooltip. Module-level so it isn't re-allocated on every
# _render_relationship_column call (up to three times per row).
_RELATIONSHIP_STATUS_MAP = {
    "match": ("success", "mdi-check-circle", "Match"),
    "mismatch": ("warning", "mdi-alert-circle", "Mismatch"),
    "missing_nb": ("info", "mdi-plus-circle", "Not in NetBox"),
    "missing_lnms": ("secondary", "mdi-database-off", "Not in LibreNMS"),
}

# The statuses of a link that LibreNMS reports and NetBox does not have.
_REPORTED_LINK = ("missing_nb", "mismatch")

# (row key, mdi icon, singular, plural, device_only, tooltip prefix) per downward relationship
# view. These describe what is attached to the row rather than what the row is attached to, so
# they carry a count, no status colour and no sync button: the members sync from their own rows.
# device_only mirrors the upward pill's rule, since VMInterface has no lag field.
#
# The last entry is the untyped one. LibreNMS reports that two ports are stacked without saying
# what kind of relationship it is, and its high/low position does not say which side is the
# composite either, so a pair no rule classified is shown on both rows and claims neither.
_MEMBER_BADGES = (
    ("librenms_lag_member_names", "mdi-vector-combine", "member", "members", True, "In LibreNMS"),
    ("librenms_sub_interface_names", "mdi-file-tree", "sub-interface", "sub-interfaces", False, "In LibreNMS"),
    ("librenms_bridge_member_names", "mdi-bridge", "bridged port", "bridged ports", False, "In LibreNMS"),
    (
        "librenms_stacked_port_names",
        "mdi-layers-outline",
        "stacked port",
        "stacked ports",
        False,
        "LibreNMS stacks these with this port, but no rule says how",
    ),
)

# A Linux bridge can hold dozens of ports, and a title attribute that long is unreadable.
_MEMBER_TOOLTIP_LIMIT = 15


# Per-field sync verdict to the colour the sync tab's key explains: red "not present in NetBox",
# orange "mismatched values", green "matching values".
_VERDICT_CSS_CLASS = {ABSENT: "text-danger", DIFFERS: "text-warning", MATCHES: "text-success", NOT_SYNCED: "text-muted"}


_OWNER_UNRESOLVED_HINT = (
    "Select the Virtual Chassis member this interface belongs to: the interface rules depend on its platform."
)


# The sync-state filter value of each row state; every other row state is unclassified.
_FILTER_SYNC_STATE = {ROW_IN_SYNC: MATCHING, ROW_DIFFERS: MISMATCHED, ROW_ABSENT: NOT_IN_NETBOX}

# Each textual column whose text the filters read, in display order; the actions column has no header.
_FILTER_COLUMNS = (
    "device_selection",
    "name",
    "type",
    "speed",
    "vlans",
    "mac_address",
    "mtu",
    "enabled",
    "description",
    "librenms_id",
    "parent",
    "actions",
)


class _Pill(NamedTuple):
    """One pill or button of a cell: the text it shows, and a function that returns its markup."""

    label: str
    markup: Callable[[], str]


class LibreNMSInterfaceTable(tables.Table):
    """Table for displaying LibreNMS interface data."""

    # Show at most this many VLANs inline; the rest are summarised as "+N more".
    _MAX_INLINE_VLANS = 3

    # NetBox object class these rows sync against. Driven by the table subclass rather than
    # a runtime ``self.device.cluster`` probe — a cluster-less VM has a falsy ``cluster`` and
    # would otherwise be misclassified as a device, sending the sync POST to the wrong endpoint.
    sync_object_type = "device"

    class Meta:
        """Meta options for LibreNMSInterfaceTable."""

        sequence = [
            "selection",
            "name",
            "type",
            "speed",
            "vlans",
            "mac_address",
            "mtu",
            "enabled",
            "description",
            "librenms_id",
            "parent",
            "actions",
        ]
        attrs = {
            "class": "table table-hover object-list",
            "id": "librenms-interface-table",
            "th": SYNC_TABLE_HEADER_ATTRS,
        }

    def __init__(self, *args, device=None, interface_name_field=None, server_key=None, user=None, **kwargs):
        """Initialize table with device context and interface name field."""
        self.device = device
        # The viewer decides whether a cell shows NetBox's refusal message (TypeRefusal.text_for); None never does.
        self.user = user
        self.interface_name_field = interface_name_field or get_interface_name_field()
        # Default the key so render_librenms_id's own_id(self.server_key) lookup
        # falls back to the "default" server entry; a None key would miss {"default": 42} values.
        self.server_key = server_key or "default"
        # The columns that the sync form of the user excludes; bind_request() sets them.
        self.excluded_columns = ()
        # Donor "migrated mode": when set, the bulk sync form is hidden and donors must
        # not mutate relationship state. Suppress the per-row relationship sync buttons too,
        # otherwise librenms_sync.js could still POST them and sync a migrated donor.
        self.migrated_to_marker = False
        # The page query the Rebind button posts with; bind_request() sets it.
        self.sync_query = None

        # Retarget the two columns per instance. ``base_columns`` and ``_meta`` are class
        # attributes, so writing to them here would retarget every later table in this worker
        # process. ``extra_columns`` is applied to Table.__init__'s own copy, and the accessor
        # must be set before it runs because BoundColumn.accessor is cached during binding.
        # Submit the stable LibreNMS port ID: display names can collide when ifDescr is active.
        selection_column = copy.deepcopy(type(self).base_columns["selection"])
        selection_column.accessor = "port_id"
        name_column = copy.deepcopy(type(self).base_columns["name"])
        name_column.accessor = self.interface_name_field

        super().__init__(
            *args,
            extra_columns=[("selection", selection_column), ("name", name_column)],
            row_attrs={
                "data-interface": lambda record: record.get(self.interface_name_field),
                "data-name": lambda record: record.get(self.interface_name_field),
                "data-enabled": lambda record: (
                    str(record.get("ifAdminStatus")).lower() if record.get("ifAdminStatus") is not None else ""
                ),
                "data-port-id": lambda record: str(record.get("port_id") or ""),
                "data-member-of-lag": lambda record: str(record.get("librenms_lag_port_id") or ""),
                "data-lag-name": lambda record: str(record.get("librenms_lag_name") or ""),
                "data-parent-port-id": lambda record: str(record.get("librenms_parent_port_id") or ""),
                "data-parent-name": lambda record: str(record.get("librenms_parent_name") or ""),
                "data-bridge-port-id": lambda record: str(record.get("librenms_bridge_port_id") or ""),
                "data-bridge-name": lambda record: str(record.get("librenms_bridge_name") or ""),
                "data-rule-state": self._row_rule_state,
            },
            **kwargs,
        )
        self.tab = "interfaces"
        self.prefix = "interfaces_"

    selection = ToggleColumn(
        orderable=False,
        visible=True,
        attrs={
            "td": {"data-col": "selection"},
            "input": {
                "name": "select",
                "disabled": lambda record: None if record.get("sync_target_resolvable", True) else "disabled",
            },
        },
    )
    name = tables.Column(verbose_name="Name", attrs={"td": {"data-col": "name"}})
    type = tables.Column(
        accessor="ifType",
        verbose_name="Interface Type",
        attrs={"td": {"data-col": "type"}},
    )
    speed = tables.Column(accessor="ifSpeed", verbose_name="Speed", attrs={"td": {"data-col": "speed"}})
    mac_address = tables.Column(
        accessor="ifPhysAddress",
        verbose_name="MAC Address",
        attrs={"td": {"data-col": "mac_address"}},
    )
    mtu = tables.Column(accessor="ifMtu", verbose_name="MTU", attrs={"td": {"data-col": "mtu"}})
    # render_enabled reads the row, so the cell never falls back to the empty mark.
    enabled = BooleanColumn(verbose_name="Enabled", empty_values=(), attrs={"td": {"data-col": "enabled"}})
    description = tables.Column(
        accessor="ifAlias",
        verbose_name="Description",
        attrs={"td": {"data-col": "description"}},
    )
    librenms_id = tables.Column(
        accessor="port_id",
        verbose_name="LibreNMS ID",
        attrs={"td": {"data-col": "librenms_id"}},
    )
    parent = tables.Column(
        verbose_name="Relationships",
        orderable=False,
        empty_values=(),
        attrs={"td": {"data-col": "parent"}},
    )
    vlans = tables.Column(
        verbose_name="VLANs",
        empty_values=(),
        orderable=False,
        attrs={"td": {"data-col": "vlans"}},
    )
    actions = tables.Column(
        verbose_name="",
        empty_values=(),
        orderable=False,
        attrs={"td": {"data-col": "actions"}},
    )

    def row_sync_state(self, record):
        """Return the row's cached sync state (``interface_diff.row_sync_state``)."""
        return row_sync_state(record, server_key=self.server_key)

    def _row_rule_state(self, record):
        """Return the blocked row state the browser reads (``data-rule-state``), or an empty string."""
        # The rule decision alone decides a blocked state, so this reads no NetBox interface.
        return blocked_row_state(record["plan"].decision) or ""

    def filter_spec(self):
        """Return the filter columns of this table variant, each with the text its cell shows."""
        names = [column.name for column in self.columns.itervisible()]
        columns = tuple(
            FilterColumn(
                name=name,
                label=str(self.columns[name].header),
                text=getattr(self, f"text_{name}"),
                has_field=name != "actions",
            )
            for name in _FILTER_COLUMNS
            if name in names
        )
        return FilterSpec(prefix=self.prefix, columns=columns, sync_state=self.filter_sync_state)

    def filter_sync_state(self, record):
        """Return the row's sync-state filter value, or None for a row no sync-state filter shows."""
        return _FILTER_SYNC_STATE.get(self.row_sync_state(record).state)

    def text_name(self, record):
        """Return the visible text of the name cell."""
        return cell_text(record.get(self.interface_name_field), self.default)

    def text_speed(self, record):
        """Return the visible text of the speed cell."""
        value = record.get("ifSpeed")
        return self.default if value in EMPTY_CELL_VALUES else humanize_speed(convert_speed_to_kbps(value))

    def text_mac_address(self, record):
        """Return the visible text of the MAC address cell."""
        value = record.get("ifPhysAddress")
        return self.default if value in EMPTY_CELL_VALUES else format_mac_address(value)

    def text_mtu(self, record):
        """Return the visible text of the MTU cell."""
        return cell_text(record.get("ifMtu"), self.default)

    def text_enabled(self, record):
        """Return the visible text of the enabled cell: the state a sync writes."""
        return "Enabled" if interface_enabled_from_port(record) else "Disabled"

    def text_description(self, record):
        """Return the visible text of the description cell."""
        return cell_text(record.get("ifAlias"), self.default)

    def text_librenms_id(self, record):
        """Return the visible text of the LibreNMS ID cell."""
        return cell_text(record.get("port_id"), self.default)

    def text_type(self, record):
        """Return the visible text of the type cell, which names the NetBox type a sync keeps."""
        value = record.get("ifType")
        if value in EMPTY_CELL_VALUES:
            return self.default
        return str(self._type_cell(value, record)[1])

    def text_vlans(self, record):
        """Return the visible text of the VLAN summary, without its tooltip or hidden inputs."""
        all_vlans = self._collect_row_vlans(record)
        if not all_vlans:
            return "—"
        # The icon of an unresolved VLAN follows a space, so the visible text keeps that space before the comma.
        text = ", ".join(
            f"{outcome.vid}({vlan_type})" + (" " if self._vlan_note(outcome) else "")
            for vlan_type, outcome in all_vlans[: self._MAX_INLINE_VLANS]
        )
        hidden = len(all_vlans) - self._MAX_INLINE_VLANS
        return f"{text} +{hidden} more" if hidden > 0 else text

    def text_parent(self, record):
        """Return the visible text of the relationship column: the label of each pill."""
        return " ".join(pill.label for pill in self._relationship_pills(record) if pill.label)

    def text_actions(self, record):
        """Return the visible text of the actions cell: the rule pill, Rebind or Sync."""
        action = self._row_action(record)
        return action.label if action else ""

    def render_selection(self, value, bound_column, record):
        """Render the row checkbox, except on a row the interface write check refuses."""
        # An owner-unresolved row keeps its checkbox, so the bulk VC member action can reach it.
        if self._row_rule_state(record) in (ROW_IGNORED, ROW_AMBIGUOUS, ROW_INCOMPLETE):
            return ""
        return bound_column.column.render(value=value, bound_column=bound_column, record=record)

    def render_vlans(self, value, record):
        """
        Render VLANs column showing untagged and tagged VLANs.

        Format: "100(U), 200(T), 300(T)" or "100(U)" for access ports.

        Color logic:
        - Red + warning icon: VLAN not in its NetBox scope (cannot sync)
        - Orange + warning icon: several VLAN groups match the VLAN (cannot sync until the user chooses one)
        - Red: Not present in NetBox (no VLAN assigned on interface)
        - Orange: Mismatched (different untagged VLAN assigned)
        - Green: Matching (VLAN matches NetBox assignment)

        Compact display: shows up to 3 VLANs inline, then summarizes.
        An edit button opens the VLAN detail modal.
        Hidden inputs store per-VLAN group assignments for form submission.

        Args:
            value (object): The column value.
            record (dict): The interface table row.

        Returns:
            SafeString: The rendered VLAN summary and controls.

        """
        all_vlans = self._collect_row_vlans(record)
        if not all_vlans:
            return mark_safe("—")

        summary = self._render_vlan_summary(all_vlans, record["netbox_interface"])
        inherited = self._render_vlan_inherited_badge(record)

        # Keep the LibreNMS VLAN summary visible, but do not expose or submit NetBox scope
        # details for a row whose owner is outside the user's Device view scope, or for a row
        # that no sync may write.
        if not record.get("sync_target_resolvable", True) or self._row_rule_state(record):
            return format_html("{}{}", summary, inherited)

        interface_name = record.get(self.interface_name_field, "")
        row_key = self._vlan_row_key(record)
        return format_html(
            '<span title="{}">{}</span>{}{}{}',
            self._render_vlan_tooltip(all_vlans, record["plan"].vlan_groups),
            summary,
            inherited,
            self._render_vlan_edit_button(record, all_vlans, interface_name, row_key),
            self._render_vlan_hidden_inputs(all_vlans, interface_name, row_key),
        )

    @staticmethod
    def _render_vlan_inherited_badge(record):
        """Mark a row whose VLANs were filled from the other end of its LAG, not reported."""
        donor = record.get("vlan_inherited_from")
        if not donor:
            return ""
        note = format_html("Inherited from {}: LibreNMS reported no VLANs on this port", donor)
        return format_html(" {}", note_icon("mdi-arrow-right-bottom text-muted", note))

    @staticmethod
    def _collect_row_vlans(record):
        """Return the planned VLANs of a row as ``(type, outcome)`` pairs: untagged first, then tagged by VID."""
        vlans = record["plan"].vlans
        untagged = [("U", vlans.untagged)] if vlans.untagged else []
        return untagged + [("T", outcome) for outcome in sorted(vlans.tagged, key=lambda outcome: outcome.vid)]

    @staticmethod
    def _vlan_row_key(record):
        """Return the port id the sync view reads back out of the rendered form field names."""
        # The sync view reads vlan_group_<canonical port id>_<vid>, so a raw value such as "010" would be dropped.
        return str(record["plan"].port_id)

    @staticmethod
    def _vlan_note(outcome):
        """Return the icon that says why one VLAN has no NetBox VLAN, or an empty string."""
        state = outcome.resolution.state
        if state is VLANState.RESOLVED:
            return ""
        if state is VLANState.AMBIGUOUS:
            note = note_icon("mdi-alert text-warning", "Several NetBox VLANs match this VID\u2014choose a VLAN group")
        else:
            note = note_icon("mdi-alert text-danger", "VLAN not in NetBox\u2014use VLAN Sync first to create it")
        return format_html(" {}", note)

    @staticmethod
    def _vlan_scope_name(outcome, groups):
        """Return what a text says of the scope of one VLAN: the group, Global, or why there is no VLAN."""
        resolution = outcome.resolution
        if resolution.state is VLANState.AMBIGUOUS:
            return "Ambiguous"
        if resolution.state is not VLANState.RESOLVED:
            return "Not in NetBox"
        group_id = choice_group(resolution.scope)
        return "Global" if group_id is None else next(group.name for group in groups if group.pk == group_id)

    def _render_vlan_summary(self, all_vlans, interface):
        """Render up to three coloured VLANs inline, then count the rest."""
        # Escape the LibreNMS-sourced VID (XSS, issue #105 class); the note is already safe.
        inline_parts = [
            format_html(
                '<span class="{}">{}({}){}</span>',
                vlan_css_class(vlan_type, outcome.resolution, interface),
                outcome.vid,
                vlan_type,
                self._vlan_note(outcome),
            )
            for vlan_type, outcome in all_vlans[: self._MAX_INLINE_VLANS]
        ]
        # inline_parts are already escaped SafeStrings; join them and keep the result safe.
        summary = mark_safe(", ".join(str(part) for part in inline_parts))
        if len(all_vlans) > self._MAX_INLINE_VLANS:
            summary = format_html(
                '{} <span class="text-muted">+{} more</span>', summary, len(all_vlans) - self._MAX_INLINE_VLANS
            )
        return summary

    def _render_vlan_tooltip(self, all_vlans, groups):
        """Render the title attribute naming the scope each VLAN resolved to."""
        # The "&#10;" separator is a literal newline entity for the title attribute, so join the
        # escaped lines and mark the whole tooltip safe.
        tooltip_lines = [
            format_html(
                "VLAN {}({}) → {}{}",
                outcome.vid,
                vlan_type,
                "" if outcome.vlan is not None else "⚠ ",
                self._vlan_scope_name(outcome, groups),
            )
            for vlan_type, outcome in all_vlans
        ]
        return mark_safe("&#10;".join(str(line) for line in tooltip_lines))

    @staticmethod
    def _render_vlan_hidden_inputs(all_vlans, interface_name, row_key):
        """Render the choice of each VLAN that the sync view reads; a VID without one scope submits no choice."""
        hidden_inputs = [
            format_html(
                '<input type="hidden" name="vlan_group_{}_{}" '
                'value="{}" class="vlan-group-hidden" '
                'data-interface="{}" data-vid="{}"{}>',
                row_key,
                outcome.vid,
                outcome.resolution.scope or "",
                interface_name,
                outcome.vid,
                "" if outcome.resolution.scope else mark_safe(" disabled"),
            )
            for _vlan_type, outcome in all_vlans
        ]
        return mark_safe("".join(str(field) for field in hidden_inputs))

    def _vlan_modal_json(self, record, all_vlans):
        """Serialize the per-VLAN state the edit modal renders."""
        groups = record["plan"].vlan_groups
        return json_module.dumps(
            [
                {
                    "vid": outcome.vid,
                    "type": vlan_type,
                    # The choice value of the scope, or an empty string while the user must choose one.
                    "scope": outcome.resolution.scope or "",
                    "group_name": self._vlan_scope_name(outcome, groups),
                    "css": vlan_css_class(vlan_type, outcome.resolution, record["netbox_interface"]),
                    "state": outcome.resolution.state,
                }
                for vlan_type, outcome in all_vlans
            ]
        )

    @staticmethod
    def _vlan_group_options_json(record):
        """Serialize the scope dropdown options, global first."""
        options = [{"id": scope_choice(None), "name": "-- No Group (Global) --", "scope": ""}]
        options.extend(
            {"id": scope_choice(group.pk), "name": group.name, "scope": str(group.scope) if group.scope else ""}
            for group in record["plan"].vlan_groups
        )
        return json_module.dumps(options)

    def _render_vlan_edit_button(self, record, all_vlans, interface_name, row_key):
        """Render the button that opens the VLAN group modal for this row; a row that no choice can sync has none."""
        if not record["sync_target_resolvable"]:
            return ""
        return format_html(
            '<button type="button" class="btn btn-sm btn-link p-0 ms-1 vlan-edit-btn" '
            'data-interface="{}" '
            'data-row-key="{}" '
            'data-device-id="{}" '
            "data-vlans='{}' "
            "data-vlan-groups='{}' "
            'title="Edit VLAN group assignments">'
            '<i class="mdi mdi-pencil"></i></button>',
            interface_name,
            row_key,
            record["selected_object_id"],
            # Escape the JSON for safe embedding in the HTML attributes.
            escape(self._vlan_modal_json(record, all_vlans)),
            escape(self._vlan_group_options_json(record)),
        )

    # Each render method below shows its column's text function, so a filter matches what the cell shows.
    def render_speed(self, value, record):
        """Render interface speed with appropriate styling based on comparison with NetBox."""
        return self._render_field(self.text_speed(record), record, "speed")

    def render_name(self, value, record):
        """Render interface name with appropriate styling based on comparison with NetBox."""
        # Row markers (OOB, Shared LOM) belong to the relationship column; see render_parent.
        return self._render_field(self.text_name(record), record, "name")

    def render_enabled(self, value, record):
        """Render the enabled state the sync would write, coloured by how NetBox compares."""
        # Read the row, not the column value: the two callers pass different things (the bound
        # column passes the row's parsed "enabled", the row re-render passes raw ifAdminStatus),
        # and only the row carries the rule the writer applies to an absent ifAdminStatus.
        return self._render_field(self.text_enabled(record), record, "enabled")

    def render_description(self, value, record):
        """Render interface description with appropriate styling based on comparison with NetBox."""
        return self._render_field(self.text_description(record), record, "description")

    def render_mac_address(self, value, record):
        """Render MAC address with appropriate styling based on comparison with NetBox."""
        return self._render_field(self.text_mac_address(record), record, "mac_address")

    def render_mtu(self, value, record):
        """Render MTU with appropriate styling based on comparison with NetBox."""
        return self._render_field(self.text_mtu(record), record, "mtu")

    def render_librenms_id(self, value, record):
        """
        Render the LibreNMS port_id, coloured by how it compares to NetBox.

        Red when the interface doesn't exist in NetBox or carries no librenms_id custom
        field, orange when the stored id differs from this LibreNMS port_id, green when
        they match.

        Args:
            value: The LibreNMS port_id to render.
            record (dict): The table row, read for NetBox interface/existence state.

        Returns:
            SafeString: The coloured ``<span>`` markup for the port_id.

        """
        value = self.text_librenms_id(record)
        state = self.row_sync_state(record)
        if state.state in BLOCKED_ROW_STATES:
            return format_html('<span class="text-muted">{}</span>', value)
        if state.state == ROW_ABSENT:
            return format_html('<span class="text-danger">{}</span>', value)

        # The verdict decides whether a sync would write the id; the stored value is read only to
        # name it in the tooltip, and to split "never stored" from "stored something else".
        netbox_librenms_id = read_mapping(record["netbox_interface"]).own_id(self.server_key)
        if netbox_librenms_id is None:
            return format_html(
                '<span class="text-danger" title="No librenms_id custom field value found">{}</span>', value
            )
        if state.verdict("librenms_id") == DIFFERS:
            return format_html(
                '<span class="text-warning" title="Existing LibreNMS ID: {}">{}</span>', netbox_librenms_id, value
            )
        return format_html('<span class="text-success">{}</span>', value)

    def render_parent(self, value, record):
        """
        Render the combined relationship column.

        Each pill of ``_relationship_pills`` is stacked vertically: the row markers, then the LAG,
        parent and bridge relationships (each a compact badge with its sync button), then the
        member counts. Each sync button keeps its relationship-specific CSS class for the shared
        JavaScript handler.

        Args:
            value: The cell value (unused; the row drives rendering).
            record (dict): The table row with relationship status and name fields.

        Returns:
            SafeString: The stacked relationship markup, or empty when no pill applies.

        """
        return mark_safe("".join(str(pill.markup()) for pill in self._relationship_pills(record)))

    def _relationship_pills(self, record):
        """Return the pills of the relationship column, in display order."""
        pills = []

        # Where the row came from, before what it is attached to. Both markers describe the row
        # itself rather than a NetBox relationship, so they lead the stack and carry no sync
        # button. The cable and module tables still badge their name column: those have no
        # relationship column to move into.
        if record.get("_source") == OOB_INVENTORY_SOURCE:
            pills.append(self._info_pill("purple", "mdi-chip", "OOB", "From OOB controller"))
        if record.get("_dedup_conflict"):
            pills.append(
                self._info_pill("warning", "mdi-content-duplicate", "Shared LOM", "Same MAC seen on both main and OOB")
            )
        plan = record["plan"]
        name_owner = record["reported_name_owner"]
        refusal = plan.shown_refusal(self.excluded_columns)
        if name_owner is not None:
            pills.append(
                self._info_pill(
                    "danger", "mdi-alert-circle", f"Name held by port {name_owner.port_id}", name_owner.explanation()
                )
            )
        elif refusal is not None:
            # The rule pill or the Shared LOM marker already says why, and a row in sync needs no sync.
            told = self._row_rule_state(record) or record.get("_dedup_conflict")
            if not told and self.row_sync_state(record).state != ROW_IN_SYNC:
                label = "Name conflict" if record["synced_name_contested"] else "Cannot sync"
                pills.append(
                    self._info_pill("danger", "mdi-alert-circle", label, f"The interface is not synced: {refusal}")
                )
        elif record.get("synced_name_is_derived"):
            synced_name = record.get("synced_name")
            pills.append(
                self._info_pill(
                    "info", "mdi-form-textbox", f"Will sync as {synced_name}", f"Will sync as {synced_name}"
                )
            )

        kept_name = plan.kept_name if refusal is None and "name" not in self.excluded_columns else None
        if kept_name is not None and kept_name.holder_shown:
            name = plan.interface.name
            note = f"A sync leaves the name {name}, because another NetBox interface has the name {kept_name.reported}"
            pills.append(self._info_pill("warning", "mdi-form-textbox", f"Keeps name {name}", note))

        # LAG membership is device-only: VMInterface has no `lag` field and SyncInterfaceLagView
        # 404s virtualmachine, so never render a LAG line/button on a VM table (it could only
        # error). Parent/sub-interface sync is still supported for VMs.
        # What a sync of only this row does.
        links = link_writes(plan, self.excluded_columns, {plan.port_id: True}) if plan.effects is not None else {}
        for relation, type_label in (("lag", "LAG"), ("parent", "Parent"), ("bridge", "Bridge")):
            sync_status = record.get(f"{relation}_sync_status")
            if sync_status is None or (relation == "lag" and self.sync_object_type == "virtualmachine"):
                continue
            pills.append(
                self._relationship_pill(
                    type_label=type_label,
                    lnms_name=record.get(f"librenms_{relation}_name"),
                    lnms_port_id=record.get(f"librenms_{relation}_port_id"),
                    sync_status=sync_status,
                    record=record,
                    btn_class=f"{relation}-sync-btn",
                    data_related_key=f"data-{relation}-port-id",
                    target_resolvable=record.get(f"{relation}_target_resolvable", True),
                    note=self._link_note(plan, links.get(relation), relation) if sync_status in _REPORTED_LINK else "",
                )
            )

        # What is attached to this row, after what it is attached to. The count comes from the
        # device's whole port_stack, so it is right even when no member is on this page.
        for row_key, icon, singular, plural, device_only, tooltip_prefix in _MEMBER_BADGES:
            if device_only and self.sync_object_type == "virtualmachine":
                continue
            member_names = record.get(row_key) or []
            if member_names:
                pills.append(self._member_count_pill(member_names, icon, singular, plural, tooltip_prefix))
        return pills

    def _link_note(self, plan, link, relation):
        """Return what a sync does with a link that it does not simply set, or an empty string."""
        if link is None:
            return ""
        if link.refusal is not None:
            return plan.link_refusal(relation, link.refusal)
        name = plan.relation_names[relation]
        if link.target is None:
            return f"A sync sets this link only when it also writes {name}"
        outcome = getattr(plan.effects, relation)
        if outcome.promotes_as_synced and outcome.promotion_refusal and "type" not in self.excluded_columns:
            return f"A sync that also writes {name} does not set this link; {outcome.promotion_refusal}"
        return ""

    def _rule_pill(self, record):
        """Return the pill that says why the interface rules block this row, or None."""
        state = self._row_rule_state(record)
        if not state:
            return None
        if state == ROW_IGNORED:
            reason = decision_reason(record["plan"].decision)
            return self._info_pill("secondary", "mdi-eye-off", "Ignored", f"Not synced: {reason}")
        if state == ROW_AMBIGUOUS:
            reason = decision_reason(record["plan"].decision)
            return self._info_pill("warning", "mdi-alert", "Ambiguous rules", f"Not synced: {reason}")
        if state == ROW_INCOMPLETE:
            reason = decision_reason(record["plan"].decision)
            return self._info_pill("warning", "mdi-refresh", "Refresh needed", f"Not synced: {reason}")
        # A short label on one line keeps the actions column narrow; the title gives the full hint.
        return self._info_pill("warning", "mdi-help-circle", "Select\u00a0member", _OWNER_UNRESOLVED_HINT)

    def _member_count_pill(self, member_names, icon, singular, plural, tooltip_prefix):
        """
        Return one "N members" pill naming the LibreNMS ports attached to this row.

        Args:
            member_names (list[str]): The member names, in the inversion's order.
            icon (str): Material Design icon class.
            singular (str): The noun for one member.
            plural (str): The noun for several.
            tooltip_prefix (str): What the tooltip says before the names.

        Returns:
            _Pill: The pill.

        """
        count = len(member_names)
        listed = ", ".join(member_names[:_MEMBER_TOOLTIP_LIMIT])
        if count > _MEMBER_TOOLTIP_LIMIT:
            listed = f"{listed}, +{count - _MEMBER_TOOLTIP_LIMIT} more"
        noun = singular if count == 1 else plural
        return self._info_pill("secondary", icon, f"{count} {noun}", f"{tooltip_prefix}: {listed}")

    def _resolve_row_member_id(self, record):
        """
        Resolve the id of the device/VM that owns this row's interface.

        The relationship sync button (``data-object-id``) and the VC member dropdown
        (:meth:`VCInterfaceTable.render_device_selection`) must agree on the owner: the JS posts
        the dropdown's value as the object id, so if the button resolved a different device the
        sync POSTs to the wrong member and 404s (a non-ethernet sub-interface owned by another
        member is the classic case). Both call this. The view attributes every row to its owner, so
        the table never re-attributes one. Preference, most to least authoritative: (1) the matched
        NetBox interface's device, (2) the row-selected object stamped during enrichment or the
        cross-page verify path, (3) the viewed device. A row owned by a member the user may not
        view has no owner here.

        Args:
            record (dict): The interface table row whose owner is resolved.

        Returns:
            int | str: The owning object's ID, or an empty string when no device is available.

        """
        if record.get("member_withheld"):
            return ""
        nb_iface = record.get("netbox_interface")
        if nb_iface is not None and getattr(nb_iface, "device_id", None):
            return nb_iface.device_id
        row_object_id = record.get("selected_object_id")
        if row_object_id:
            return row_object_id
        return self.device.pk if self.device else ""

    def _info_pill(self, color, icon, label, title):
        """Return one non-status pill; ``_render_info_pill`` gives its markup."""
        return _Pill(label, lambda: self._render_info_pill(color, icon, label, title))

    def _relationship_pill(self, *, type_label, lnms_name, **render_args):
        """Return one relationship pill; ``_render_relationship_column`` gives its markup."""
        display_name = lnms_name or ""
        label = f"{type_label} {display_name}" if type_label and display_name else display_name or type_label
        return _Pill(
            label,
            lambda: self._render_relationship_column(type_label=type_label, lnms_name=lnms_name, **render_args),
        )

    @staticmethod
    def _render_info_pill(color, icon, label, title):
        """
        Render one non-status pill in the relationship column's badge language.

        Used for the row-origin markers and for the member counts: both state a fact about the
        row rather than a sync verdict, so neither carries a status colour or a sync button.
        Matches the wrapper and badge classes :meth:`_render_relationship_column` emits, so they
        stack with the LAG/Parent/Bridge pills instead of reading as a separate control.
        Tabler's light (``-lt``) variants ship their own readable text colour in both themes.

        Args:
            color (str): Tabler colour name, used as ``bg-<color>-lt``.
            icon (str): Material Design icon class.
            label (str): The short pill text.
            title (str): The hover description.

        Returns:
            SafeString: The pill markup.

        """
        return format_html(
            '<div class="lh-sm">'
            '<span class="badge bg-{}-lt fw-normal d-inline-flex align-items-center gap-1 text-wrap text-start" title="{}">'
            '<i class="mdi {}"></i>{}</span></div>',
            color,
            title,
            icon,
            label,
        )

    def _render_relationship_column(
        self,
        lnms_name,
        lnms_port_id,
        sync_status,
        record,
        btn_class,
        data_related_key,
        type_label="",
        target_resolvable=True,
        note="",
    ):
        """
        Render one compact relationship pill.

        Renders a Tabler light (``-lt``) badge holding a status icon + the relationship
        ``type_label`` + the LibreNMS name, with the full status text in the badge
        ``title``. Status is conveyed by colour + icon rather than a long inline word
        (e.g. "Not in LibreNMS"), so the column stays glanceable and doesn't clump/wrap
        to several lines on narrow screens. The ``-lt`` variants ship their own
        readable text colour in both light and dark themes (and are exempt from the
        bare-``bg-*`` badge guard).

        Args:
            lnms_name: The LibreNMS-side relationship name to display.
            lnms_port_id: The LibreNMS port_id of the related interface (drives the
                sync button).
            sync_status: The relationship sync status (match/mismatch/missing_nb/
                missing_lnms), or None to render nothing.
            record (dict): The table row, read for port/interface context.
            btn_class (str): The sync-button CSS class.
            data_related_key (str): The data attribute carrying the related port_id.
            type_label (str): The short relationship label ("LAG" / "Parent").
            target_resolvable: Whether the relationship target can be resolved for synchronization.
            note (str): What a sync of the row does with the link, for the title.

        Returns:
            SafeString: The pill markup (plus a sync button when applicable).

        """
        # Colour + icon read at a glance; the text is the tooltip. Map hoisted to the module-level
        # _RELATIONSHIP_STATUS_MAP so it isn't rebuilt on every call.
        color, icon, status_text = _RELATIONSHIP_STATUS_MAP.get(
            sync_status, ("secondary", "mdi-help-circle", sync_status)
        )
        badge_css = f"bg-{color}-lt"

        # format_html() escapes its args, so it's the single escape point for the name.
        # (A manual escape() here was redundant — it returns a SafeString that format_html's
        # conditional_escape passes through, so it didn't double-encode, just obscured intent.)
        display_name = lnms_name or ""
        if type_label and display_name:
            badge_text = format_html("{} {}", type_label, display_name)
        elif display_name:
            badge_text = display_name
        else:
            badge_text = type_label  # may be "" (e.g. missing_lnms with no name) → icon-only pill
        title = f"{type_label}: {status_text}" if type_label else status_text
        if note:
            title = f"{title}. {note}"
        badge = format_html(
            '<span class="badge {} fw-normal d-inline-flex align-items-center gap-1 text-wrap text-start" title="{}">'
            '<i class="mdi {}"></i>{}</span>',
            badge_css,
            title,
            icon,
            badge_text,
        )

        # Show the inline sync button when LibreNMS has a relationship to apply (lnms_port_id
        # set) and NetBox either lacks it (missing_nb) or holds a DIFFERENT one (mismatch) —
        # in both cases the row can be reconciled to the LibreNMS value from here. missing_lnms
        # is excluded by the lnms_port_id guard (nothing to sync to), and a migrated donor page
        # suppresses the control entirely: the per-row relationship buttons POST
        # directly via librenms_sync.js, so leaving it active would let a migrated donor mutate
        # parent/LAG state despite the bulk form being hidden.
        if (
            sync_status in ("missing_nb", "mismatch")
            and lnms_port_id
            and record.get("netbox_interface") is not None
            and record.get("relationship_source_resolvable", True)
            and target_resolvable
            and not self.migrated_to_marker
            and not self._row_rule_state(record)
        ):
            port_id = record.get("port_id") or ""
            # Resolve the owning member the same way the VC member dropdown does, so the button's
            # data-object-id and the dropdown agree (the JS posts the dropdown value, so a
            # disagreement would 404). See _resolve_row_member_id.
            object_id = self._resolve_row_member_id(record)
            if not object_id:
                # No resolvable owner. reverse() would raise NoReverseMatch and take down the
                # whole table render, so degrade this one cell the way target_resolvable does.
                return format_html('<div class="lh-sm">{}</div>', badge)
            object_type = self.sync_object_type
            route_name = {
                "lag-sync-btn": "sync_interface_lag",
                "parent-sync-btn": "sync_interface_parent",
                "bridge-sync-btn": "sync_interface_bridge",
            }[btn_class]
            sync_url = reverse(
                f"plugins:netbox_librenms_plugin:{route_name}",
                kwargs={"object_type": object_type, "object_id": object_id},
            )
            # A mismatch click overwrites the differing NetBox relationship with the LibreNMS
            # value, so spell that out in the tooltip rather than the generic "Sync".
            sync_title = (
                f"Update {type_label or 'relationship'} to match LibreNMS"
                if sync_status == "mismatch"
                else "Sync relationship"
            )
            btn = format_html(
                ' <button type="button" class="btn btn-sm btn-link p-0 {}" '
                'data-port-id="{}" {}="{}" '
                'data-object-type="{}" data-object-id="{}" '
                'data-sync-url="{}" '
                'title="{}" aria-label="{}">'
                '<i class="mdi mdi-sync"></i></button>',
                btn_class,
                port_id,
                data_related_key,
                lnms_port_id,
                object_type,
                object_id,
                sync_url,
                sync_title,
                sync_title,
            )
            # lh-sm keeps the LAG/Parent lines tightly stacked; a narrow cell wraps the button under the pill.
            return format_html('<div class="lh-sm">{} {}</div>', badge, btn)

        return format_html('<div class="lh-sm">{}</div>', badge)

    def _field_css_class(self, record, field):
        """Return one field's colour, read from the row's single sync verdict."""
        return _VERDICT_CSS_CLASS[self.row_sync_state(record).verdict(field)]

    def _render_field(self, value, record, field):
        """Render a field value coloured by how a sync would treat it."""
        # value is an untrusted LibreNMS field (ifName, description, MAC, …). Use format_html so
        # it is auto-escaped — a device reporting e.g. ifName="<img src=x onerror=alert(1)>" must
        # not render as live HTML (stored XSS, issue #105). The class names stay literal.
        return format_html('<span class="{}">{}</span>', self._field_css_class(record, field), value)

    def render_actions(self, value, record):
        """
        Render the button that syncs this one row, or the pill that says why no sync is offered.

        A plain submit inside the tab's existing form, carrying the row's LibreNMS port ID the
        way the cables tab does, so the row goes through the same view, permissions and cache
        checks as the bulk action. Shown only where a sync would do something: the row must
        differ from NetBox, and its target must be one this user can write. A row the interface
        rules block shows its rule pill here instead.

        Args:
            value (object): The column value, unused.
            record (dict): The interface table row.

        Returns:
            SafeString: The button or pill markup, or an empty cell.

        """
        action = self._row_action(record)
        return action.markup() if action else ""

    def _row_action(self, record):
        """Return what the actions cell offers (the rule pill, Rebind or Sync) as a pill, or None."""
        if rule_pill := self._rule_pill(record):
            return rule_pill
        # A migrated donor renders no form at all, so a submit button here would do nothing.
        if self.migrated_to_marker or not record.get("sync_target_resolvable", True):
            return None
        plan = record["plan"]
        # A Sync cannot claim a name that a stale port holds, so the row offers Rebind instead.
        name_owner = record.get("reported_name_owner")
        if (
            name_owner is not None
            and name_owner.status == NAME_OWNER_STALE
            and record.get("reported_name_owner_changeable")
            and record.get("netbox_interface") is None
            and self.device is not None
        ):
            return _Pill("Rebind", lambda: self._render_rebind_button(plan.port_id, name_owner))
        # A refused row says why in its relationship cell.
        if plan.shown_refusal(self.excluded_columns) is not None or self.row_sync_state(record).state == ROW_IN_SYNC:
            return None
        return _Pill(
            "Sync",
            lambda: format_html(
                '<button type="submit" class="btn btn-sm btn-primary" name="sync_one" value="{}"'
                ' title="Sync only this interface">Sync</button>',
                plan.port_id,
            ),
        )

    def _render_rebind_button(self, port_id, name_owner):
        """
        Render the Rebind button for an unbound row whose reported name a stale port holds.

        The button posts the tab's form to the rebind endpoint, which re-derives every fact from
        the cached snapshot and trusts only the row's port ID. Its URL carries the page query, so
        the tab comes back with the same filters and page.

        Args:
            port_id (int): The row's LibreNMS port ID.
            name_owner (ReportedNameOwner): The stale port that holds the row's reported name.

        Returns:
            SafeString: The button markup.

        """
        url = reverse(
            "plugins:netbox_librenms_plugin:rebind_interface_port",
            kwargs={"object_type": self.sync_object_type, "object_id": self.device.pk},
        )
        # The holder's port travels with the row, so the server refuses when it changed after render.
        return format_html(
            '<input type="hidden" name="rebind_expected_port_{}" value="{}">'
            '<button type="submit" class="btn btn-sm btn-warning" name="rebind_one" value="{}"'
            ' formaction="{}" data-confirm="{}" title="{}">Rebind</button>',
            port_id,
            name_owner.port_id,
            port_id,
            self.sync_query.url(url, {"interface_name_field": self.interface_name_field}),
            f"Move the LibreNMS binding of NetBox interface '{name_owner.name}' from port "
            f"{name_owner.port_id} to port {port_id}? The interface keeps its IP addresses and cables.",
            name_owner.explanation(),
        )

    def render_type(self, value, record):
        """Render the type a sync writes, from the row's rule decision, coloured by how NetBox compares."""
        css_class, text, note = self._type_cell(value, record)
        return format_html('<span class="{}">{} {}</span>', css_class, text, note)

    def _type_cell(self, value, record):
        """
        Return the type cell as its colour class, its visible text and its note icon.

        Args:
            value (object): The LibreNMS ifType.
            record (dict): The interface table row.

        Returns:
            tuple: The colour class, the text (the type a sync writes or keeps) and the note icon.

        """
        decision = record["plan"].decision
        if decision is None:
            return "text-muted", value, note_icon("mdi-help-circle-outline", _OWNER_UNRESOLVED_HINT)
        if decision.kind in (RuleDecisionKind.IGNORE, RuleDecisionKind.INCOMPLETE):
            icon = "mdi-eye-off" if decision.kind is RuleDecisionKind.IGNORE else "mdi-refresh"
            return "text-muted", value, note_icon(icon, format_html("Not synced: {}", decision_reason(decision)))
        if decision.kind is RuleDecisionKind.AMBIGUOUS:
            note = note_icon("mdi-alert", format_html("Not synced: {}", decision_reason(decision)))
            return "text-warning", value, note
        state = self.row_sync_state(record)
        if state.type_kept is not None:
            # The sync keeps the NetBox type, so the cell names that type and says why.
            text = record["netbox_interface"].type
            note = note_icon("mdi-lock-outline", state.type_kept.note_for(self.user))
        elif decision.kind is RuleDecisionKind.SET_TYPE:
            text = decision.netbox_type
            note = note_icon(
                "mdi-link-variant",
                format_html("Set by interface {} from LibreNMS type {}", rule_names(decision.rules), value),
            )
        else:
            # Name the ifType: the gap is only fixable if the user knows which rule to add.
            text = value
            note = note_icon(
                "mdi-link-variant-off",
                format_html(
                    "No interface rule sets a type for ifType {}; the sync leaves the NetBox type unchanged", value
                ),
            )
        # An unmapped port stays red even on a matched row: the sync holds no opinion on the type,
        # and the column is the only place that gap is visible. It is not a row difference.
        if state.state == ROW_ABSENT or decision.kind is RuleDecisionKind.UNMAPPED:
            return "text-danger", text, note
        return self._field_css_class(record, "type"), text, note

    def format_interface_data(self, port_data):
        """Return the rendered cells of one interface row, for a repaint."""
        interface_name = port_data.get(self.interface_name_field)

        formatted_data = {
            # The member decides the rules, so the checkbox and the greyed state follow it.
            "selection": self.render_selection(port_data.get("port_id"), self.columns["selection"], port_data),
            "rule_state": self._row_rule_state(port_data),
            "name": self.render_name(interface_name, port_data),
            "type": self.render_type(port_data.get("ifType"), port_data),
            "speed": self.render_speed(port_data.get("ifSpeed"), port_data),
            "mac_address": self.render_mac_address(port_data.get("ifPhysAddress"), port_data),
            "mtu": self.render_mtu(port_data.get("ifMtu"), port_data),
            "enabled": self.render_enabled(port_data.get("ifAdminStatus"), port_data),
            "description": self.render_description(port_data.get("ifAlias"), port_data),
            "vlans": self.render_vlans(None, port_data),
            # The librenms_id badge's colour is member-specific (it compares this port_id
            # against the resolved NetBox interface's device librenms_id), so a VC member
            # switch must repaint it too — otherwise it keeps the previous member's
            # match/mismatch state. The column accessor is "port_id" (see the column def).
            "librenms_id": self.render_librenms_id(port_data.get("port_id"), port_data),
            # Render from the relationship enrichment keys the caller stamps onto
            # port_data; absent enrichment it returns "" (safe empty cell).
            "parent": self.render_parent(None, port_data),
            # The row's own sync button: its visibility follows the re-resolved member's diff,
            # so a member switch that brings the row into sync must clear it.
            "actions": self.render_actions(None, port_data),
        }
        for relation in ("lag", "parent", "bridge"):
            for attribute in ("port_id", "name"):
                key = f"librenms_{relation}_{attribute}"
                formatted_data[key] = port_data.get(key)

        return formatted_data

    def bind_request(self, request):
        """Read what the cells need from the request: the page query, and the columns that the user excludes."""
        self.sync_query = SyncQuery.from_request(request)
        columns = interface_sync_options_menu(request)["exclude_columns"]
        self.excluded_columns = tuple(column["value"] for column in columns if column["checked"])

    def configure(self, request):
        """Order and paginate the table from the page query, which every hop of the tab carries."""
        self.bind_request(request)
        paginate_sync_table(self, request)


class VCInterfaceTable(LibreNMSInterfaceTable):
    """Table for displaying Virtual Chassis interface data."""

    device_selection = tables.Column(
        verbose_name="Virtual Chassis member",
        accessor="device",
        orderable=False,
        empty_values=[],
        attrs={"td": {"class": "device-selection-col", "data-col": "device_selection"}},
    )

    def __init__(self, *args, device=None, chassis, interface_name_field=None, **kwargs):
        """Initialize VC interface table with device, its chassis scope and name field."""
        super().__init__(*args, device=device, interface_name_field=interface_name_field, **kwargs)
        # The member dropdowns offer only the members the user may view.
        self._vc_members = list(chassis.visible)
        # Ensure device_selection column is visible
        if hasattr(self.device, "virtual_chassis") and self.device.virtual_chassis:
            self.columns.show("device_selection")

    def render_device_selection(self, value, record):
        """
        Render a device selection dropdown for virtual chassis members.

        The method determines the selected member based on interface type and name.
        It returns an HTML select element with appropriate member options.

        Args:
            value (object): The column value.
            record (dict): The interface table row.

        Returns:
            SafeString: The HTML select element with the available member options.

        """
        members = self._vc_members
        interface_name = record.get(self.interface_name_field)
        port_id = record.get("port_id") or ""

        options = render_vc_member_options(members, self._selected_member_id(record))

        # Create unique base ID for TomSelect components
        base_id = f"device_selection_{port_id}"
        disabled = mark_safe(' disabled="disabled"') if not record.get("sync_target_resolvable", True) else ""

        return format_html(
            '<select name="device_selection_{0}" id="{1}" class="form-select vc-member-select" '
            'data-interface="{2}" data-row-id="{0}"{4}>{3}</select>',
            port_id,
            base_id,
            interface_name,
            options,
            disabled,
        )

    def _selected_member_id(self, record):
        """
        Return the member the row's dropdown selects, or None when the row's owner is unresolved.

        The dropdown defaults to the owner the relationship sync button resolves (matched NetBox
        interface's device, then cross-page selection), so the JS, which posts this dropdown's value
        as the sync object id, cannot disagree with the button and 404. An unresolved owner, or an
        owner the user may not view, selects no member, so the sync POST carries none and refuses the row.

        Args:
            record (dict): The interface table row.

        Returns:
            int | None: The selected member's ID.

        """
        if record.get("member_withheld") or blocked_row_state(record["plan"].decision) == ROW_OWNER_UNRESOLVED:
            return None
        return self._resolve_row_member_id(record) or self.device.id

    def text_device_selection(self, record):
        """Return the label of the option the member dropdown shows as selected."""
        selected = selected_vc_member(self._vc_members, self._selected_member_id(record))
        return str(selected.name) if selected is not None else VC_MEMBER_PLACEHOLDER

    def format_interface_data(self, port_data):
        """Format interface data including VC device selection column."""
        formatted_data = super().format_interface_data(port_data)
        formatted_data["device_selection"] = self.render_device_selection(None, port_data)
        return formatted_data

    class Meta:
        """Meta options for VCInterfaceTable."""

        sequence = [
            "selection",
            "device_selection",
            "name",
            "type",
            "speed",
            "vlans",
            "mac_address",
            "mtu",
            "enabled",
            "description",
            "librenms_id",
            "parent",
            "actions",
        ]
        attrs = {
            "class": "table table-hover object-list",
            "id": "librenms-interface-table",
            "th": SYNC_TABLE_HEADER_ATTRS,
        }


class LibreNMSVMInterfaceTable(LibreNMSInterfaceTable):
    """Table for displaying LibreNMS VM interface data."""

    # These rows sync against VirtualMachine objects regardless of whether the VM has a cluster.
    sync_object_type = "virtualmachine"

    class Meta(LibreNMSInterfaceTable.Meta):
        """Meta options for LibreNMSVMInterfaceTable."""

        sequence = [
            "selection",
            "name",
            "vlans",
            "mac_address",
            "mtu",
            "enabled",
            "description",
            "librenms_id",
            # VMInterface supports sub-interface parents (LAG is skipped for VMs), and the
            # relationship sync path resolves VMInterface targets — so the Parent/LAG column
            # must be exposed here too, otherwise the feature is unreachable on VM pages.
            "parent",
            "actions",
        ]
        attrs = {
            "class": "table table-hover object-list",
            "id": "librenms-interface-table-vm",
            "th": SYNC_TABLE_HEADER_ATTRS,
        }

    # Remove the type and speed column for VMs
    type = None
    speed = None
