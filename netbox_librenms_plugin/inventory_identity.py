"""Physical inventory indices, without capture or discovery."""

from netbox_librenms_plugin.inventory_tree import TRANSCEIVER_API_ROW_KEY, entity_index
from netbox_librenms_plugin.module_grants import duplicate_inventory_indices


def physical_class(row: dict) -> str:
    """Return the trimmed entPhysicalClass of *row*; "" when it is missing, blank or not a string."""
    value = row.get("entPhysicalClass")
    return value.strip() if isinstance(value, str) else ""


def select_vc_parent_index(root_rows: list) -> int | None:
    """Return the index of the root that holds the stack members: a stack root first, else a chassis root."""
    for wanted in ("stack", "chassis"):
        for row in root_rows:
            if isinstance(row, dict) and physical_class(row) == wanted:
                # A parent index 0 means no parent, so a root at index 0 holds no member.
                index = entity_index(row.get("entPhysicalIndex"))
                if index is not None:
                    return index
    return None


class InventoryParents(dict):
    """
    ``{index: row}`` of the inventory rows that can hold another row; ``children`` lists the rows below each one.

    ENTITY-MIB indexes start at 1, so a parent index 0 means no parent. A transceiver API row holds
    no row: its index comes from the transceiver API, so an ENTITY-MIB row that names it names
    another, missing row. An index that two rows report names no row: it is in ``repeated``, not in
    the map. ``children`` keeps every row that names a parent of the map, also a row without a valid
    index of its own.
    """

    def __init__(self, rows):
        rows = list(rows)
        self.repeated = duplicate_inventory_indices(rows)
        super().__init__(
            (index, row)
            for row in rows
            if (index := entity_index(row.get("entPhysicalIndex"))) is not None
            and index not in self.repeated
            and not row.get(TRANSCEIVER_API_ROW_KEY)
        )
        self.children = {}
        for row in rows:
            if (parent := entity_index(row.get("entPhysicalContainedIn"))) in self:
                self.children.setdefault(parent, []).append(row)


def inventory_parents(rows) -> InventoryParents:
    """Return the :class:`InventoryParents` of *rows*: the one parent lookup of every inventory walk."""
    return InventoryParents(rows)
