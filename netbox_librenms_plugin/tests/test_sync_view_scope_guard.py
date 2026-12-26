"""
The sync tabs read IPAddress, VRF and interface rows only through the actor's view scope.

The scan fails on an ``IPAddress``/``VRF`` manager chain in the sync tab modules, an
``Interface``/``VMInterface`` manager chain in the IP tab modules, and an ``<x>.interfaces.<m>``
read of a subject's interfaces, when the chain does not pass through a ``"view"`` or ``"change"``
restrict or ``visible_to()``: a view or a change grant shows an object. Another action does not count
for a read. The scope module ``sync_view_scope.py`` is not scanned, and each other exception names one
function, the first method of the chain, and its reason.

Limits: the scan reads direct chains and the simple local aliases they start (``qs =
IPAddress.objects`` and ``rows = obj.interfaces`` are flagged where they are bound). It does not
follow calls between functions, ``getattr``, a manager reached through another related object or
through an expression (``self.get_interfaces(obj).model.objects``), or ``restricted_queryset()``.
A second scan covers the view-only lookup of a Device or a VirtualMachine in the handlers of the tabs, which
would refuse a chassis member that the tab and its Verify accept.
The ``Interface``/``VMInterface`` rule covers only the IP tab modules: in the other modules about 14
functions read interfaces on purpose (attribution catalogs, locked writers, name collision checks),
and a list of that size would hide a new read rather than show it.
"""

import ast
from pathlib import Path

import pytest

from netbox_librenms_plugin.sync_view_scope import DISPLAY_ACTIONS

PACKAGE = Path(__file__).resolve().parent.parent
SCANNED = ("assessment", "views/base", "views/object_sync", "views/sync", "tables")
MODELS = {"IPAddress", "VRF"}
# The IP tab modules also read interfaces only through the view scope.
IP_TAB_MODULES = {"views/base/ip_addresses_view.py", "views/sync/ip_addresses.py", "assessment/ip_addresses.py"}
IP_TAB_MODELS = {"Interface", "VMInterface"}
MANAGERS = {"objects", "_default_manager", "_base_manager"}

# One entry per function and first manager method: the reason the unscoped chain is safe there.
ALLOWED = {
    (
        "views/sync/ip_addresses.py",
        "SyncIPAddressesView._classify_ip_change",
        "create",
    ): "creates the address; the writer reads it back with saved_in_scope for add and view",
    (
        "views/sync/ip_addresses.py",
        "_vrf_collision_refusal",
        "filter",
    ): "a VRF create collision needs every VRF; it names a VRF only when the user may view each one",
    (
        "views/sync/migrate.py",
        "_reconcile_donor_device_ip_fks",
        "select_for_update",
    ): "the locked designation move; the designation mechanism increment moves it behind the view scope",
    (
        "views/sync/migrate.py",
        "_addresses_on",
        "filter",
    ): "every address that an interface move re-homes; the move reads each one back with saved_in_scope",
    (
        "views/sync/ip_addresses.py",
        "SyncIPAddressesView._build_interface_creation_state",
        "filter",
    ): "the locked binding catalog of the interface create: a port bound on a hidden interface must block the create",
    (
        "views/object_sync/devices.py",
        "DeviceInterfaceTableView.get_interfaces",
        "interfaces.all",
    ): "the attribution catalog of the interface tab; a row shows an interface only through the view-scoped ids",
    (
        "views/object_sync/vms.py",
        "VMInterfaceTableView.get_interfaces",
        "interfaces.all",
    ): "the attribution catalog of the interface tab; a row shows an interface only through the view-scoped ids",
    (
        "views/base/modules_view.py",
        "BaseModuleTableView._count_adoptable_template_interfaces",
        "interfaces.filter",
    ): "a short cut before the adoption count; the count shows a number, never an interface",
}


def is_view_restrict(call):
    """Return whether *call* is ``.restrict(user)``, or ``.restrict(user, <action>)`` with a view or a change action."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "restrict"):
        return False
    action = call.args[1] if len(call.args) > 1 else None
    for keyword in call.keywords:
        if keyword.arg == "action":
            action = keyword.value
    return action is None or (isinstance(action, ast.Constant) and action.value in DISPLAY_ACTIONS)


def is_visible_to(call, chain):
    """Return whether *call* is ``visible_to(<chain>, user)``."""
    return isinstance(call.func, ast.Name) and call.func.id == "visible_to" and call.args[:1] == [chain]


def view_restricted_above(node, parents):
    """Return whether the chain that continues from *node* passes through a view restrict."""
    current = node
    while True:
        parent = parents.get(current)
        if isinstance(parent, ast.Attribute) and parent.value is current:
            current = parent
        elif isinstance(parent, ast.Call) and parent.func is current:
            if is_view_restrict(parent):
                return True
            current = parent
        elif isinstance(parent, ast.Call) and is_visible_to(parent, current):
            return True
        else:
            return False


def _is_subject_interfaces(node, parents):
    """Return whether *node* is ``<x>.interfaces`` read as a related manager, or bound to a local alias."""
    parent = parents.get(node)
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "interfaces"
        and isinstance(node.value, (ast.Name, ast.Attribute))
        and (
            (isinstance(parent, ast.Attribute) and parent.value is node)
            or (isinstance(parent, ast.Assign) and parent.value is node)
        )
    )


def _unscoped_chains(tree, models=MODELS):
    """Return ``(function, first method, line)`` of each *models* manager or subject interface read without a view restrict."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = []
    for node in ast.walk(tree):
        if _is_subject_interfaces(node, parents):
            prefix = "interfaces."
        elif (
            isinstance(node, ast.Attribute)
            and node.attr in MANAGERS
            and isinstance(node.value, ast.Name)
            and node.value.id in models
        ):
            prefix = ""
        else:
            continue
        parent = parents.get(node)
        method = parent.attr if isinstance(parent, ast.Attribute) and parent.value is node else None
        if not view_restricted_above(node, parents):
            found.append((_function_name(node, parents), method and prefix + method, node.lineno))
    return found


def _function_name(node, parents):
    """Return the dotted name of the class and function that hold *node*, or ``<module>``."""
    names = []
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(current.name)
        current = parents.get(current)
    return ".".join(reversed(names)) or "<module>"


def _scan(source, models=MODELS):
    return [line for _function, _method, line in _unscoped_chains(ast.parse(source), models)]


@pytest.mark.parametrize(
    "source",
    [
        "IPAddress.objects.filter(address='192.0.2.1/24')",
        "VRF.objects.all()",
        "IPAddress.objects.restrict(user, 'delete').filter(pk=1)",
        "IPAddress.objects.restrict(user, action='add').first()",
        "rows = IPAddress.objects\nrows.filter(pk=1)",
        "IPAddress._default_manager.get(pk=1)",
        "IPAddress.objects.create(address='192.0.2.1/24')",
        "obj.interfaces.first()",
        "self.object.interfaces.filter(name='eth0').exists()",
        "device.interfaces.restrict(user, 'delete').all()",
        "rows = obj.interfaces\nrows.first()",
    ],
    ids=[
        "filter",
        "all",
        "delete-restrict",
        "add-keyword",
        "alias",
        "default-manager",
        "create",
        "subject-interfaces",
        "attribute-subject-interfaces",
        "subject-interfaces-delete-restrict",
        "subject-interfaces-alias",
    ],
)
def test_an_unscoped_chain_is_found(source):
    assert _scan(source) == [1]


@pytest.mark.parametrize(
    "source",
    [
        "Interface.objects.filter(device=obj)",
        "VMInterface.objects.get(pk=1)",
        "rows = Interface.objects\nrows.filter(device=obj)",
        "Interface.objects.restrict(user, 'delete').filter(device=obj)",
    ],
    ids=["interface", "vm-interface", "alias", "delete-restrict"],
)
def test_an_unscoped_interface_chain_is_found_in_the_ip_tab(source):
    assert _scan(source, MODELS | IP_TAB_MODELS) == [1]
    assert _scan(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "IPAddress.objects.restrict(user, 'view').filter(pk=1)",
        "VRF.objects.restrict(user).filter(pk=1)",
        "IPAddress.objects.restrict(user, action='view').values_list('pk', flat=True)",
        "qs = IPAddress.objects.restrict(request.user, 'view')\nqs.filter(pk=1)",
        "self.restricted_queryset(VRF).get(pk=1)",
        "Device.objects.filter(pk=1)",
        "obj.interfaces.restrict(user, 'view').first()",
        "scope.interfaces()",
        "Interface.objects.restrict(user, 'view').filter(device=obj)",
        "port.get('interfaces')",
        "rows = obj.interfaces.restrict(user, 'view')\nrows.first()",
        "IPAddress.objects.restrict(user, 'change').filter(pk=1)",
        "visible_to(IPAddress.objects.all(), user).filter(pk=1)",
        "visible_to(obj.interfaces.all(), user).first()",
    ],
    ids=[
        "view",
        "default-action",
        "view-keyword",
        "alias-of-scoped",
        "restricted-queryset",
        "other-model",
        "subject-interfaces-view",
        "scope-interfaces",
        "interface-view",
        "dict-key",
        "subject-interfaces-alias-view",
        "change",
        "visible-to",
        "subject-interfaces-visible-to",
    ],
)
def test_a_view_scoped_chain_passes(source):
    assert _scan(source, MODELS | IP_TAB_MODELS) == []


def test_the_sync_tab_modules_read_addresses_vrfs_and_interfaces_through_the_view_scope():
    files = [path for folder in SCANNED for path in sorted((PACKAGE / folder).rglob("*.py"))]
    assert files, "the scan found no module"
    assert IP_TAB_MODULES <= {path.relative_to(PACKAGE).as_posix() for path in files}
    found = []
    allowed_seen = set()
    for path in files:
        relative = path.relative_to(PACKAGE).as_posix()
        models = MODELS | IP_TAB_MODELS if relative in IP_TAB_MODULES else MODELS
        for function, method, line in _unscoped_chains(ast.parse(path.read_text(encoding="utf-8")), models):
            if (relative, function, method) in ALLOWED:
                allowed_seen.add((relative, function, method))
            else:
                found.append(f"{relative}:{line} in {function}")

    assert found == [], "Read through SyncViewScope or visible_to():\n" + "\n".join(found)
    # A stale exception would hide a new chain in that function, so each one must still be needed.
    assert allowed_seen == set(ALLOWED)


# The handlers of the tabs: a tab names each object that they look up, and a change grant shows it too.
TAB_HANDLERS = (
    "views/base/cables_view.py",
    "views/base/interfaces_view.py",
    "views/base/ip_addresses_view.py",
    "views/base/modules_view.py",
    "views/base/vlan_table_view.py",
    "views/object_sync/cache_status.py",
    "views/object_sync/devices.py",
    "views/sync/cables.py",
    "views/sync/interfaces.py",
    "views/sync/ip_addresses.py",
    "views/sync/modules.py",
    "views/sync/vlans.py",
)
VIEW_DEFAULT_LOOKUPS = {"restricted_queryset", "restrict_object_or_404"}


def _is_page_object_model(node):
    """Return whether *node* names the model of a page object: ``Device``, ``VirtualMachine`` or ``<x>.model``."""
    if isinstance(node, ast.Name):
        return node.id in {"Device", "VirtualMachine"}
    return isinstance(node, ast.Attribute) and node.attr == "model"


def _view_only_owner_lookups(source):
    """Return the line of each view-only lookup of a Device or a VirtualMachine: no action, or the ``"view"`` action."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in VIEW_DEFAULT_LOOKUPS
        and node.args
        and _is_page_object_model(node.args[0])
        and all(
            isinstance(action, ast.Constant) and action.value == "view"
            for action in (*node.args[1:2], *(word.value for word in node.keywords if word.arg == "action"))
        )
    ]


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        ("self.restricted_queryset(Device).filter(pk=1)", [1]),
        ('self.restricted_queryset(Device, "view").first()', [1]),
        ("self.restrict_object_or_404(Device, pk=1)", [1]),
        ('self.restrict_object_or_404(VirtualMachine, action="view", pk=1)', [1]),
        ("self.restrict_object_or_404(self.model, pk=1)", [1]),
        ('self.restricted_queryset(Device, "change").first()', []),
        ('self.restrict_object_or_404(Device, "change", pk=1)', []),
        ("self.restrict_object_or_404(ModuleType, pk=1)", []),
        ("self.visible_object_or_404(Device, pk=1)", []),
        ("self.visible_queryset(Device).first()", []),
    ],
)
def test_the_tab_handler_scan_finds_only_a_view_only_owner_lookup(source, lines):
    assert _view_only_owner_lookups(source) == lines


@pytest.mark.parametrize("module", TAB_HANDLERS)
def test_a_tab_handler_reads_a_device_through_the_scope_of_its_tab(module):
    source = (PACKAGE / module).read_text(encoding="utf-8")
    assert _view_only_owner_lookups(source) == [], "Use visible_queryset() or visible_object_or_404()."
