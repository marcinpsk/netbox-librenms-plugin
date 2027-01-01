from itertools import repeat

import django_tables2 as tables
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from netbox.tables.columns import ToggleColumn

from netbox_librenms_plugin.assessment.vlans import GLOBAL, VLANState, scope_choice
from netbox_librenms_plugin.constants import LIBRENMS_VLAN_STATE_ACTIVE
from netbox_librenms_plugin.sync_filters import EMPTY_CELL_VALUES, FilterColumn, FilterSpec, cell_text
from netbox_librenms_plugin.tables.draft_rows import draft_row_attrs, with_problem_marker
from netbox_librenms_plugin.utils import (
    get_vlan_sync_css_class,
    note_icon,
    paginate_sync_table,
    render_vlan_sync_action,
    vlan_sync_action_label,
    vlan_sync_comparison,
)

# The label of the group option that selects no group.
_NO_GROUP_LABEL = "-- No Group (Global) --"
# The option of a row without a usable scope; the user cannot select it.
_SELECT_GROUP_LABEL = "-- Select a group --"
# The status text and the hint of a row whose VID has no single scope or VLAN, so the row offers no operation.
_GROUP_TIE = (
    "Select a VLAN group",
    "VID exists in multiple groups at the same scope level. Please select the target group.",
)
_GROUP_UNAVAILABLE = ("Select a VLAN group", "The chosen VLAN group is not available. Please select another group.")
_GLOBAL_TIE = ("Several global VLANs", "NetBox has several global VLANs with this VID. Please select a group.")


def scope_options(groups):
    """Return the choice value and the label of each VLAN scope: Global, then each of the VLAN *groups*."""
    return [
        (GLOBAL, _NO_GROUP_LABEL),
        *((scope_choice(group.pk), f"{group.name} ({group.scope})" if group.scope else group.name) for group in groups),
    ]


def _unresolved(record):
    """Return the status text and the hint of a row that resolves to no single VLAN, or None."""
    if record.get("resolution") == VLANState.UNAVAILABLE:
        return _GROUP_UNAVAILABLE
    if record.get("resolution") == VLANState.AMBIGUOUS:
        return _GLOBAL_TIE if record["scope"] == GLOBAL else _GROUP_TIE
    return None


class _VLANSelectionColumn(ToggleColumn):
    """Render a selection control only for rows with a usable VLAN identity."""

    def render(self, value, bound_column, record):
        if record.get("vid_error"):
            return ""
        checkbox = with_problem_marker(super().render(value, bound_column, record), record)
        if _unresolved(record) is None:
            return checkbox
        # Without JavaScript the review step takes the row with the group that the user selected in it.
        return format_html('{}<noscript><input type="checkbox" name="select" value="{}"></noscript>', checkbox, value)


class LibreNMSVLANTable(tables.Table):
    """
    Table for displaying LibreNMS VLAN data for a device.

    Shows VLANs configured on the device and their sync status with NetBox.
    Includes per-row VLAN group selection dropdown.
    """

    class Meta:
        sequence = [
            "selection",
            "vlan_id",
            "name",
            "vlan_group_selection",
            "type",
            "state",
            "status",
        ]
        attrs = {
            "class": "table table-hover object-list",
            "id": "librenms-vlan-table",
        }
        row_attrs = {
            "data-vlan-id": lambda record: None if record.get("vid_error") else record.get("vlan_id"),
            **draft_row_attrs(lambda record: record.get("row_key")),
        }

    def __init__(self, *args, vlan_groups=None, **kwargs):
        super().__init__(*args, **kwargs)
        # A row renders the same on every page and in a row read: no position-dependent even/odd class.
        self._counter = repeat(0)
        self.tab = "vlans"
        self.prefix = "vlans_"
        # The value and the label of each option of the group select.
        self._scope_options = [
            ("", _SELECT_GROUP_LABEL),
            *scope_options(vlan_groups or ()),
        ]
        # Donor "migrated mode" renders no form, so per-row submit buttons must become status text.
        self.migrated_to_marker = False

    selection = _VLANSelectionColumn(
        orderable=False,
        visible=True,
        attrs={
            "td": {"data-col": "selection"},
            "input": {"name": "select", "disabled": lambda record: None if record.get("operation") else "disabled"},
        },
        accessor="vlan_id",
        checked=lambda value, record: record.get("selected"),
    )

    vlan_id = tables.Column(
        accessor="vlan_id",
        verbose_name="VLAN ID",
        attrs={"td": {"data-col": "vlan_id"}},
        empty_values=(),
    )

    name = tables.Column(
        accessor="name",
        verbose_name="Name",
        attrs={"td": {"data-col": "name"}},
    )

    vlan_group_selection = tables.Column(
        verbose_name="VLAN Group",
        empty_values=(),
        orderable=False,
        attrs={"td": {"data-col": "vlan_group_selection"}},
    )

    type = tables.Column(
        accessor="type",
        verbose_name="Type",
        attrs={"td": {"data-col": "type"}},
    )

    state = tables.Column(
        accessor="state",
        verbose_name="State",
        attrs={"td": {"data-col": "state"}},
    )

    status = tables.Column(
        verbose_name="Status",
        attrs={"td": {"data-col": "status"}},
        empty_values=(),
        orderable=False,
    )

    def filter_spec(self):
        """Return the filter columns of this table, each with the text its cell shows."""
        columns = self.columns
        return FilterSpec(
            prefix=self.prefix,
            columns=(
                FilterColumn("vlan_id", str(columns["vlan_id"].header), self.text_vlan_id),
                FilterColumn("name", str(columns["name"].header), self.text_name),
                FilterColumn("group", str(columns["vlan_group_selection"].header), self.text_group),
                FilterColumn("type", str(columns["type"].header), self.text_type),
                FilterColumn("state", str(columns["state"].header), self.text_state),
                FilterColumn("status", str(columns["status"].header), self.text_status, has_field=False),
            ),
            sync_state=self.filter_sync_state,
        )

    @staticmethod
    def filter_sync_state(record):
        """Return the row's sync-state filter value, or None for a row with an invalid or duplicate VID."""
        if record.get("vid_error"):
            return None
        return vlan_sync_comparison(record.get("exists_in_netbox", False), record.get("name_matches", True))

    @staticmethod
    def _invalid_vid_parts(record):
        """Return the source VID text and the error badge text of a row with an invalid or duplicate VID."""
        raw_vid = record.get("raw_vlan_id")
        if raw_vid is None:
            raw_vid = "Missing"
        elif raw_vid == "":
            raw_vid = "Empty"
        return raw_vid, record["vid_error"]

    def text_vlan_id(self, record):
        """Return the visible text of the VLAN ID cell, with the error badge of an invalid row."""
        if record.get("vid_error"):
            return "{} {}".format(*self._invalid_vid_parts(record))
        return str(record.get("vlan_id"))

    def text_name(self, record):
        """Return the visible text of the name cell."""
        return cell_text(record.get("name"), self.default)

    def text_group(self, record):
        """Return the visible text of the group cell: the option its select shows."""
        if record.get("vid_error"):
            return ""
        return dict(self._scope_options)[self._shown_scope(record)]

    def text_type(self, record):
        """Return the visible text of the type cell."""
        return cell_text(record.get("type"), self.default)

    def text_state(self, record):
        """Return the visible text of the state cell."""
        value = record.get("state")
        if value in EMPTY_CELL_VALUES:
            return self.default
        return "Active" if self._is_active(value) else "Inactive"

    def text_status(self, record):
        """Return the visible text of the status cell: the row action or the row state."""
        if record.get("vid_error"):
            return ""
        if (unresolved := _unresolved(record)) is not None:
            return unresolved[0]
        return vlan_sync_action_label(
            record.get("vlan_id"),
            record.get("exists_in_netbox", False),
            record.get("name_matches", True),
            actions_enabled=self._actions_enabled(record),
        )

    @staticmethod
    def _is_active(value):
        """Return whether a LibreNMS VLAN state is active."""
        return value == LIBRENMS_VLAN_STATE_ACTIVE or value == "active"

    def _shown_scope(self, record):
        """Return the value of the option that the row's select shows: the scope that its operation writes to, or ""."""
        scope = record.get("scope")
        return scope if any(scope == value for value, _label in self._scope_options) else ""

    def _actions_enabled(self, record):
        """Return whether the row offers an operation that a row control can submit."""
        return not self.migrated_to_marker and record.get("operation") is not None

    def render_vlan_id(self, value, record):
        """Render VLAN ID with color based on sync status."""
        if record.get("vid_error"):
            raw_vid, vid_error = self._invalid_vid_parts(record)
            return format_html(
                '<span class="text-danger">{} <span class="badge text-bg-danger">{}</span></span>',
                raw_vid,
                vid_error,
            )
        css_class = get_vlan_sync_css_class(
            record.get("exists_in_netbox", False),
            record.get("name_matches", True),
        )
        return format_html('<span class="{}">{}</span>', css_class, value)

    def render_name(self, value, record):
        """Render VLAN name with color based on sync status, and the LibreNMS name when a rule changed it."""
        css_class = get_vlan_sync_css_class(
            record.get("exists_in_netbox", False),
            record.get("name_matches", True),
        )
        librenms_name = record.get("librenms_name")
        rule_note = (
            format_html(
                " {}",
                note_icon("mdi-auto-fix text-muted", f"LibreNMS name: {librenms_name}. A VLAN name rule changed it."),
            )
            if librenms_name is not None and librenms_name != value
            else ""
        )
        # A plain column calls render only for a non-empty value, so the text is the one text_name returns.
        text = value or ""

        # Add tooltip on name mismatch
        if record.get("exists_in_netbox") and not record.get("name_matches", True):
            netbox_name = record.get("netbox_vlan_name", "")
            tooltip = f"NetBox: {netbox_name} | LibreNMS: {value}"
            return format_html('<span class="{}" title="{}">{}</span>{}', css_class, tooltip, text, rule_note)

        return format_html('<span class="{}">{}</span>{}', css_class, text, rule_note)

    def render_vlan_group_selection(self, value, record):
        """
        Render per-row VLAN group dropdown.

        It selects the scope that the row's operation synchronizes into. A row without a single scope or
        VLAN gets a hint.
        """
        if record.get("vid_error"):
            return ""
        shown = self._shown_scope(record)
        options_html = format_html_join(
            "",
            '<option value="{}"{}{}>{}</option>',
            [
                (value, " selected" if value == shown else "", "" if value else " disabled", label)
                for value, label in self._scope_options
                # The row offers the empty option only while it shows no scope.
                if value or not shown
            ],
        )
        # sync_draft.js sends a new scope as the row's draft choice; a page without JavaScript posts it for its review.
        # A required select gets no clear button; without a scope, "required" would stop the submit of the form.
        select_html = format_html(
            '<select name="vlan_group_{}" class="form-select form-select-sm vlan-sync-group-select"'
            ' data-draft-choice="group"{}>{}</select>',
            record.get("vlan_id"),
            " required" if shown else "",
            options_html,
        )

        if (unresolved := _unresolved(record)) is not None:
            return format_html("{}{}", select_html, note_icon("mdi-alert text-warning ms-1", unresolved[1]))

        return select_html

    def render_state(self, value, record):
        """Render VLAN state (active/inactive)."""
        if self._is_active(value):
            return mark_safe('<span class="text-success">Active</span>')
        return mark_safe('<span class="text-muted">Inactive</span>')

    def render_status(self, value, record):
        """Render the action or state for one VLAN synchronization row."""
        if record.get("vid_error"):
            return ""
        if (unresolved := _unresolved(record)) is not None:
            return format_html('<span class="text-danger">{}</span>', unresolved[0])
        return render_vlan_sync_action(
            record.get("vlan_id"),
            record.get("exists_in_netbox", False),
            record.get("name_matches", True),
            actions_enabled=self._actions_enabled(record),
        )

    def configure(self, request):
        """Configure the table with pagination."""
        paginate_sync_table(self, request)
