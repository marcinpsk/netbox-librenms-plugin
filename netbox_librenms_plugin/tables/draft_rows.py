"""The row attributes and the checkbox marker of the tables that keep their selection in the server draft."""

from django.utils.html import format_html

# The marker text of a selected row that the submit would refuse, by ``DraftTab.selection_problem``.
_SELECTION_PROBLEMS = {
    "pending": "Not approved yet: select it again",
    "changed": "Changed since you selected it: select it again",
    "withdrawn": "It cannot be synced now: the next sync takes it off the selection",
    "expired": "You selected it too long ago: select it again",
}


def _row_read_attribute(value):
    """Return a row read attribute for a row with a read URL, and leave a row without one bare."""
    return lambda record: value if record.get("row_read_url") else None


def draft_row_attrs(row_key):
    """
    Return the row attributes that the page's draft writer reads, for the ``row_attrs`` of a table.

    Args:
        row_key (Callable[[dict], str | None]): Returns the row key of a record.

    Returns:
        dict: The attribute functions by attribute name.

    """
    return {
        "data-row-key": row_key,
        "data-evidence": lambda record: record.get("evidence_token") or None,
        "data-evidence-changed": lambda record: "true" if record.get("selection_problem") else None,
        # The rows that a check of this row takes along, on a tab with required rows.
        "data-requires": lambda record: " ".join(record.get("requires", ())) or None,
        # sync_draft.js reads the row again with this request; the attributes stop the form's hx-* from applying.
        "hx-get": lambda record: record.get("row_read_url") or None,
        "hx-trigger": _row_read_attribute("librenms:row-read"),
        "hx-target": _row_read_attribute("this"),
        "hx-swap": _row_read_attribute("outerHTML"),
        "hx-sync": _row_read_attribute("this:replace"),
        "hx-params": _row_read_attribute("none"),
    }


def with_problem_marker(checkbox, record):
    """Return the row checkbox markup, with a marker when the submit would refuse the user's selection of the row."""
    if (problem := record.get("selection_problem")) is None:
        return checkbox
    marker = '{0}<i class="mdi mdi-alert-circle-outline text-warning ms-1" role="img" title="{1}" aria-label="{1}"></i>'
    return format_html(marker, checkbox, _SELECTION_PROBLEMS[problem])
