"""A sync write must leave each row it changes in the user's change scope, as NetBox's own edit views require."""

from contextlib import contextmanager
from uuid import uuid4

import pytest
from django.contrib import messages

from netbox_librenms_plugin.tests.cache_test_helpers import seed_module_rows
from netbox_librenms_plugin.tests.conftest import (
    install_module,
    make_device,
    make_device_with_module_bays,
    make_interface,
    make_module_type,
    make_virtual_chassis,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import seed_mapping, stored_mapping_for_test
from netbox_librenms_plugin.tests.view_test_helpers import (
    grant,
    make_request,
    make_user_with_perms,
    message_texts,
    render_module_tab,
    rendered_module_form,
)
from netbox_librenms_plugin.tests.view_test_helpers import post as view_post

# The fixtures of the cable and server-mapping tests below.
from netbox_librenms_plugin.tests.test_cable_breakout import breakout_server  # noqa: F401
from netbox_librenms_plugin.tests.test_object_server_preference import servers  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def flushed_events(monkeypatch):
    """Record the (model, pk) of each event that NetBox flushes at the end of a request, and flush it."""
    from netbox import context_managers

    flushed = set()
    flush = context_managers.flush_events

    def record(events):
        flushed.update((event["object_type"].model, event["object_id"]) for event in events)
        return flush(events)

    monkeypatch.setattr(context_managers, "flush_events", record)
    return flushed


ENT_INDEX = 11


@contextmanager
def _netbox_request(request):
    """Run the block as NetBox runs *request*, and yield the (model, pk) of each event that stays queued."""
    from netbox.context import current_request, events_queue

    request.id = uuid4()
    request_token, queue_token = current_request.set(request), events_queue.set({})
    queued = set()
    try:
        yield queued
        queued.update((event["object_type"].model, event["object_id"]) for event in events_queue.get().values())
    finally:
        current_request.reset(request_token)
        events_queue.reset(queue_token)


def _post(view_class, device, data, user, live_librenms):
    """POST *data* into *view_class* as *user* in a NetBox request; return the request and the queued events."""
    request = make_request("post", data, user=user, path="/modules/")
    view = view_class()
    view._librenms_api = live_librenms.api
    with _netbox_request(request) as queued:
        response = view_post(view, request, pk=device.pk)
    assert response.status_code == 302
    return request, queued


def _levels(request):
    return [m.level for m in messages.get_messages(request)]


def _updates(obj):
    from core.models import ObjectChange
    from django.contrib.contenttypes.models import ContentType

    return ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(obj), changed_object_id=obj.pk, action="update"
    )


def _install_user(tag, interface_change):
    """Return a user who may install a module, with the Interface change grant constrained by *interface_change*."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

    user = make_user_with_perms(
        f"{tag}-user",
        [
            ("view", Device),
            ("view", ModuleBay),
            ("view", ModuleType),
            ("add", Module),
            ("add", Interface),
            ("delete", Interface),
        ],
    )
    return grant(user, "change", Interface, constraints=interface_change)


def _carrier_install(device, module_type, user, live_librenms):
    """POST a carrier install, which has no inventory row and so needs no grant token."""
    from dcim.models import ModuleBay

    from netbox_librenms_plugin.views.sync.modules import InstallModuleView

    bay = ModuleBay.objects.get(device=device, name="Slot 1")
    data = {"module_bay_id": str(bay.pk), "module_type_id": str(module_type.pk), "server_key": "default"}
    return _post(InstallModuleView, device, data, user, live_librenms)


def _template_type(model, *names):
    from dcim.models import InterfaceTemplate

    module_type = make_module_type(model)
    for name in names:
        InterfaceTemplate.objects.create(module_type=module_type, name=name, type="1000base-t")
    return module_type


def _module_add_user(tag, add_scope=None):
    """Return a user who may install a module, whose Module add grant covers *add_scope* (default: another device)."""
    from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

    user = make_user_with_perms(
        f"{tag}-user",
        [
            ("view", Device),
            ("view", ModuleBay),
            ("view", ModuleType),
            ("change", Module),
            ("delete", Module),
            ("add", Interface),
            ("change", Interface),
            ("delete", Interface),
        ],
    )
    return grant(user, "add", Module, constraints=add_scope or {"device__name": f"{tag}-other-device"})


class TestModuleAddScope:
    """The final write check reads each Module that the write created against the add scope of the user."""

    def test_a_carrier_install_outside_the_module_add_scope_is_refused(self, live_librenms):
        from dcim.models import Module

        from netbox_librenms_plugin.views.sync.modules import MODULE_WRITE_OUTSIDE_SCOPE

        device = make_device_with_module_bays("rb-add-carrier", ["Slot 1"])
        # A carrier has no component templates, so no component check reads the new Module.
        carrier = make_module_type("RB-ADD-CARRIER")

        request, queued = _carrier_install(device, carrier, _module_add_user("rb-add-carrier"), live_librenms)

        assert not Module.objects.filter(device=device).exists()
        assert not {model for model, _pk in queued} & {"module"}
        assert message_texts(request, "error") == [MODULE_WRITE_OUTSIDE_SCOPE]
        assert messages.SUCCESS not in _levels(request)

    @pytest.mark.parametrize(
        "in_scope", [None, "parent", "child"], ids=["both-outside", "child-outside", "parent-outside"]
    )
    @pytest.mark.parametrize("action", ["install-branch", "install-selected"])
    def test_a_row_install_outside_the_module_add_scope_is_refused(self, live_librenms, action, in_scope):
        from dcim.models import Module, ModuleBayTemplate

        from netbox_librenms_plugin.views.sync.modules import (
            MODULE_WRITE_OUTSIDE_SCOPE,
            InstallBranchView,
            InstallSelectedView,
        )

        device = make_device_with_module_bays(f"rb-add-{action}", ["Slot 1"])
        seed_mapping(device, "default", own=88)
        card = make_module_type(f"RB-ADD-{action}-CARD".upper())
        ModuleBayTemplate.objects.create(module_type=card, name="Sub 1")
        sub = make_module_type(f"RB-ADD-{action}-SUB".upper())
        child = _row(sub.model, "Sub 1", entPhysicalIndex=ENT_INDEX + 1, entPhysicalContainedIn=ENT_INDEX)
        seed_module_rows(device, [_row(card.model, "Slot 1"), child], librenms_id=88)
        html = render_module_tab(device)
        if action == "install-branch":
            view_class, (_action, fields) = InstallBranchView, rendered_module_form(html, action, ENT_INDEX)
        else:
            _action, fields = rendered_module_form(html, action)
            view_class, fields = InstallSelectedView, {**fields, "select": [str(ENT_INDEX), str(ENT_INDEX + 1)]}

        # The grant can cover only the parent's bay or only the child's type, so that one module is outside the scope.
        add_scope = {
            None: None,
            "parent": {"device__name": device.name, "module_bay__name": "Slot 1"},
            "child": {"device__name": device.name, "module_type_id": sub.pk},
        }[in_scope]
        user = _module_add_user(f"rb-add-{action}", add_scope)

        request, queued = _post(view_class, device, fields, user, live_librenms)

        assert not Module.objects.filter(device=device).exists()
        assert not {model for model, _pk in queued} & {"module"}
        assert message_texts(request, "error") == [MODULE_WRITE_OUTSIDE_SCOPE]

    @pytest.mark.parametrize("action", ["install-branch", "install-selected"])
    def test_a_child_install_that_moves_its_parent_out_of_the_module_add_scope_is_refused(self, live_librenms, action):
        from dcim.models import Module, ModuleBayTemplate

        from netbox_librenms_plugin.views.sync.modules import (
            MODULE_WRITE_OUTSIDE_SCOPE,
            InstallBranchView,
            InstallSelectedView,
        )

        device = make_device_with_module_bays(f"rb-fill-{action}", ["Slot 1"])
        seed_mapping(device, "default", own=85)
        card = make_module_type(f"RB-FILL-{action}-CARD".upper())
        ModuleBayTemplate.objects.create(module_type=card, name="Sub 1")
        sub = make_module_type(f"RB-FILL-{action}-SUB".upper())
        child = _row(sub.model, "Sub 1", entPhysicalIndex=ENT_INDEX + 1, entPhysicalContainedIn=ENT_INDEX)
        seed_module_rows(device, [_row(card.model, "Slot 1"), child], librenms_id=85)
        html = render_module_tab(device)
        if action == "install-branch":
            view_class, (_action, fields) = InstallBranchView, rendered_module_form(html, action, ENT_INDEX)
        else:
            _action, fields = rendered_module_form(html, action)
            view_class, fields = InstallSelectedView, {**fields, "select": [str(ENT_INDEX), str(ENT_INDEX + 1)]}
        # The child by its type, and the parent only while its bay is empty: each is in the scope when it is created.
        user = _module_add_user(
            f"rb-fill-{action}",
            [
                {"device__name": device.name, "module_type_id": sub.pk},
                {"device__name": device.name, "modulebays__installed_module__isnull": True},
            ],
        )

        request, queued = _post(view_class, device, fields, user, live_librenms)

        assert not Module.objects.filter(device=device).exists()
        assert not {model for model, _pk in queued} & {"module"}
        assert message_texts(request, "error") == [MODULE_WRITE_OUTSIDE_SCOPE]

    def test_a_replace_outside_the_module_add_scope_is_refused(self, live_librenms):
        from dcim.models import Module

        from netbox_librenms_plugin.tests.view_test_helpers import rendered_modal_form
        from netbox_librenms_plugin.views.sync.modules import MODULE_WRITE_OUTSIDE_SCOPE, ReplaceModuleView

        device = make_device_with_module_bays("rb-add-replace", ["Slot 1"])
        seed_mapping(device, "default", own=89)
        installed = install_module(device, "Slot 1", "RB-ADD-REPLACE-OLD")
        new_type = make_module_type("RB-ADD-REPLACE-NEW")
        seed_module_rows(device, [_row(new_type.model, "Slot 1")], librenms_id=89)
        _action, fields = rendered_modal_form(device, ENT_INDEX, "replace-module")

        request, queued = _post(ReplaceModuleView, device, fields, _module_add_user("rb-add-replace"), live_librenms)

        assert Module.objects.filter(pk=installed.pk).exists()
        assert not Module.objects.filter(module_type=new_type).exists()
        assert not {model for model, _pk in queued} & {"module"}
        assert message_texts(request, "error") == [MODULE_WRITE_OUTSIDE_SCOPE]


class TestModuleComponentAdoption:
    def test_an_install_that_adopts_a_component_out_of_the_change_scope_is_refused(self, live_librenms):
        from dcim.models import Module

        device = make_device_with_module_bays("rb-adopt", ["Slot 1"])
        module_type = _template_type("RB-ADOPT-CARD", "Gi1/0/1")
        standalone = make_interface(device, "Gi1/0/1")
        user = _install_user("rb-adopt", {"module__isnull": True})

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        standalone.refresh_from_db()
        assert standalone.module_id is None
        assert not Module.objects.filter(device=device).exists()
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert messages.ERROR in _levels(request)

    def test_an_install_does_not_check_the_interfaces_that_netbox_creates_and_bridges(self, live_librenms):
        from dcim.models import Interface, InterfaceTemplate, Module

        device = make_device_with_module_bays("rb-bridge", ["Slot 1"])
        module_type = _template_type("RB-BRIDGE-CARD", "br0")
        InterfaceTemplate.objects.create(
            module_type=module_type,
            name="Gi1/0/1",
            type="1000base-t",
            bridge=InterfaceTemplate.objects.get(module_type=module_type, name="br0"),
        )
        # No interface of a module: NetBox saves the bridged interface again while the install creates it.
        user = _install_user("rb-bridge", {"module__isnull": True})

        request, _queued = _carrier_install(device, module_type, user, live_librenms)

        module = Module.objects.get(device=device)
        port = Interface.objects.get(module=module, name="Gi1/0/1")
        assert port.bridge == Interface.objects.get(module=module, name="br0")
        assert messages.ERROR not in _levels(request)

    def test_a_replace_that_adopts_a_component_out_of_the_change_scope_is_refused(self, live_librenms):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.view_test_helpers import rendered_modal_form
        from netbox_librenms_plugin.views.sync.modules import ReplaceModuleView

        device = make_device_with_module_bays("rb-replace", ["Slot 1"])
        seed_mapping(device, "default", own=81)
        installed = install_module(device, "Slot 1", "RB-REPLACE-OLD")
        new_type = _template_type("RB-REPLACE-NEW", "Gi1/0/1")
        standalone = make_interface(device, "Gi1/0/1")
        seed_module_rows(device, [_row(new_type.model, "Slot 1")], librenms_id=81)
        _action, fields = rendered_modal_form(device, ENT_INDEX, "replace-module")
        user = make_user_with_perms(
            "rb-replace-user",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("add", Module),
                ("change", Module),
                ("delete", Module),
                ("add", Interface),
                ("delete", Interface),
            ],
        )
        user = grant(user, "change", Interface, constraints={"module__isnull": True})

        request, queued = _post(ReplaceModuleView, device, fields, user, live_librenms)

        standalone.refresh_from_db()
        assert standalone.module_id is None
        assert Module.objects.filter(pk=installed.pk).exists()
        assert not Module.objects.filter(module_type=new_type).exists()
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert messages.ERROR in _levels(request)

    @pytest.mark.parametrize("action", ["install-branch", "install-selected"])
    def test_a_later_row_that_moves_an_adopted_component_out_of_the_change_scope_rolls_back_both_rows(
        self, live_librenms, action
    ):
        from dcim.models import ConsolePort, ConsolePortTemplate, Module, ModuleBayTemplate

        from netbox_librenms_plugin.views.sync.modules import (
            MODULE_WRITE_OUTSIDE_SCOPE,
            InstallBranchView,
            InstallSelectedView,
        )

        device = make_device_with_module_bays(f"rb-{action}", ["Slot 1"])
        seed_mapping(device, "default", own=86)
        card = make_module_type(f"RB-{action}-CARD".upper())
        ConsolePortTemplate.objects.create(module_type=card, name="Con1")
        ModuleBayTemplate.objects.create(module_type=card, name="Sub 1")
        sub = make_module_type(f"RB-{action}-SUB".upper())
        console = ConsolePort.objects.create(device=device, name="Con1")
        child = _row(sub.model, "Sub 1", entPhysicalIndex=ENT_INDEX + 1, entPhysicalContainedIn=ENT_INDEX)
        seed_module_rows(device, [_row(card.model, "Slot 1"), child], librenms_id=86)
        html = render_module_tab(device)
        if action == "install-branch":
            view_class, (_action, fields) = InstallBranchView, rendered_module_form(html, action, ENT_INDEX)
        else:
            _action, fields = rendered_module_form(html, action)
            view_class, fields = InstallSelectedView, {**fields, "select": [str(ENT_INDEX), str(ENT_INDEX + 1)]}
        user = _install_user(f"rb-{action}", None)
        # The console port only while its module has an empty bay: the install of the child row fills that bay.
        user = grant(user, "change", ConsolePort, constraints={"module__modulebays__installed_module__isnull": True})

        request, queued = _post(view_class, device, fields, user, live_librenms)

        console.refresh_from_db()
        assert console.module_id is None
        assert not Module.objects.filter(device=device).exists()
        assert not _updates(console).exists()
        assert ("consoleport", console.pk) not in queued
        assert message_texts(request, "error") == [MODULE_WRITE_OUTSIDE_SCOPE]


def _row(model, name, **extra):
    return {
        "entPhysicalIndex": ENT_INDEX,
        "entPhysicalModelName": model,
        "entPhysicalName": name,
        "entPhysicalDescr": name,
        "entPhysicalClass": "module",
        "entPhysicalContainedIn": 0,
        "entPhysicalSerialNum": "",
        **extra,
    }


class TestVirtualChassisNormalization:
    """The install renames the module's interfaces to the member position; each write is one row."""

    @staticmethod
    def _member(tag):
        first = make_device(f"{tag}-first")
        device = make_device_with_module_bays(f"{tag}-second", ["Slot 1"])
        make_virtual_chassis(f"{tag}-vc", first, device)
        return device

    def test_a_rename_out_of_the_change_scope_is_rolled_back_and_skipped(self, live_librenms):
        from dcim.models import Interface

        device = self._member("rb-vc-rename")
        module_type = _template_type("RB-VC-RENAME-CARD", "Te1/1/1")
        user = _install_user("rb-vc-rename", {"name__startswith": "Te1/"})

        request, _queued = _carrier_install(device, module_type, user, live_librenms)

        interface = Interface.objects.get(device=device, module__module_type=module_type)
        assert interface.name == "Te1/1/1"
        assert not _updates(interface).exists()
        assert messages.WARNING in _levels(request)
        assert messages.ERROR not in _levels(request)

    def test_an_adoption_out_of_the_change_scope_is_rolled_back_and_skipped(self, live_librenms):
        from dcim.models import Interface

        device = self._member("rb-vc-adopt")
        module_type = _template_type("RB-VC-ADOPT-CARD", "Te1/1/1")
        standalone = make_interface(device, "Te2/1/1")
        user = _install_user("rb-vc-adopt", [{"module__isnull": True}, {"name__startswith": "Te1/"}])

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        standalone.refresh_from_db()
        assert standalone.module_id is None
        assert Interface.objects.filter(device=device, module__module_type=module_type, name="Te1/1/1").exists()
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert messages.WARNING in _levels(request)

    def test_a_rename_onto_a_standalone_interface_never_deletes_an_adopted_interface(self, live_librenms):
        device = self._member("rb-vc-preexisting")
        module_type = _template_type("RB-VC-PREEXISTING-CARD", "Te1/1/1")
        adopted = make_interface(device, "Te1/1/1")
        adopted.description = "uplink to core"
        adopted.save()
        standalone = make_interface(device, "Te2/1/1")
        user = _install_user("rb-vc-preexisting", None)

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        adopted.refresh_from_db()
        standalone.refresh_from_db()
        assert adopted.module.module_type == module_type
        assert (adopted.name, adopted.description) == ("Te1/1/1", "uplink to core")
        assert standalone.module_id is None
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert messages.WARNING in _levels(request)
        assert messages.ERROR not in _levels(request)

    def test_an_adoption_that_ends_the_delete_grant_keeps_the_generated_interface(self, live_librenms):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        device = self._member("rb-vc-nodelete")
        module_type = _template_type("RB-VC-NODELETE-CARD", "Te1/1/1")
        standalone = make_interface(device, "Te2/1/1")
        user = make_user_with_perms(
            "rb-vc-nodelete-user",
            [("view", Device), ("view", ModuleBay), ("view", ModuleType), ("add", Module), ("add", Interface)],
        )
        user = grant(user, "change", Interface)
        # Each interface only while its device has a standalone interface: the adoption of Te2/1/1 ends that.
        user = grant(user, "delete", Interface, constraints={"device__interfaces__module__isnull": True})

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        standalone.refresh_from_db()
        assert standalone.module_id is None
        assert Interface.objects.filter(device=device, module__module_type=module_type, name="Te1/1/1").exists()
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert messages.WARNING in _levels(request)
        assert messages.ERROR not in _levels(request)

    def test_an_adoption_that_starts_the_delete_grant_keeps_both_interfaces(self, live_librenms):
        from dcim.models import Device, Interface, Module, ModuleBay, ModuleType

        device = self._member("rb-vc-latedelete")
        module_type = _template_type("RB-VC-LATEDELETE-CARD", "Te1/1/1")
        standalone = make_interface(device, "Te2/1/1")
        user = make_user_with_perms(
            "rb-vc-latedelete-user",
            [("view", Device), ("view", ModuleBay), ("view", ModuleType), ("add", Module), ("add", Interface)],
        )
        user = grant(user, "change", Interface)
        # Each interface only while Te2/1/1 of its device is in a module: only the adoption of Te2/1/1 starts that.
        user = grant(
            user,
            "delete",
            Interface,
            constraints={"device__interfaces__name": "Te2/1/1", "device__interfaces__module__isnull": False},
        )

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        standalone.refresh_from_db()
        assert standalone.module_id is None
        assert Interface.objects.filter(device=device, module__module_type=module_type, name="Te1/1/1").exists()
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert messages.WARNING in _levels(request)
        assert messages.ERROR not in _levels(request)

    def test_a_rename_that_moves_an_adopted_interface_out_of_the_change_scope_refuses_the_install(self, live_librenms):
        from dcim.models import Interface, InterfaceTemplate, Module

        device = self._member("rb-vc-lag")
        module_type = _template_type("RB-VC-LAG-CARD", "Te1/1/2")
        InterfaceTemplate.objects.create(module_type=module_type, name="Te1/1/1", type="lag")
        lag = make_interface(device, "Te1/1/1", iface_type="lag")
        port = Interface.objects.create(device=device, name="Te1/1/2", type="1000base-t", lag=lag)
        # Each LAG, and a port only while its LAG keeps its name: the rename of the adopted LAG ends that.
        user = _install_user("rb-vc-lag", [{"type": "lag"}, {"lag__name": "Te1/1/1"}])

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        lag.refresh_from_db()
        port.refresh_from_db()
        assert (lag.name, lag.module_id, port.module_id) == ("Te1/1/1", None, None)
        assert not Module.objects.filter(device=device).exists()
        assert not _updates(lag).exists()
        assert not _updates(port).exists()
        assert not {("interface", lag.pk), ("interface", port.pk)} & queued
        assert messages.ERROR in _levels(request)
        assert messages.SUCCESS not in _levels(request)

    def test_a_rename_that_moves_an_adopted_console_port_out_of_the_change_scope_refuses_the_install(
        self, live_librenms
    ):
        from dcim.models import ConsolePort, ConsolePortTemplate, Module

        device = self._member("rb-vc-console")
        module_type = _template_type("RB-VC-CONSOLE-CARD", "Te1/1/1")
        ConsolePortTemplate.objects.create(module_type=module_type, name="Con1")
        standalone = make_interface(device, "Te1/1/1")
        console = ConsolePort.objects.create(device=device, name="Con1")
        user = _install_user("rb-vc-console", None)
        # The console port only while its device has Te1/1/1: the rename of the adopted interface ends that.
        user = grant(user, "change", ConsolePort, constraints={"device__interfaces__name": "Te1/1/1"})

        request, queued = _carrier_install(device, module_type, user, live_librenms)

        standalone.refresh_from_db()
        console.refresh_from_db()
        assert (standalone.name, standalone.module_id, console.module_id) == ("Te1/1/1", None, None)
        assert not Module.objects.filter(device=device).exists()
        assert not _updates(console).exists()
        assert not {("interface", standalone.pk), ("consoleport", console.pk)} & queued
        assert messages.ERROR in _levels(request)
        assert messages.SUCCESS not in _levels(request)

    def test_a_rename_that_moves_an_adopted_console_port_out_of_the_change_scope_refuses_the_replace(
        self, live_librenms
    ):
        from dcim.models import ConsolePort, ConsolePortTemplate, Device, Interface, Module, ModuleBay, ModuleType

        from netbox_librenms_plugin.tests.view_test_helpers import rendered_modal_form, stack_inventory
        from netbox_librenms_plugin.views.sync.modules import MODULE_WRITE_OUTSIDE_SCOPE, ReplaceModuleView

        first = make_device("rb-vc-replace-first", serial="RB-VC-REPLACE-1")
        device = make_device_with_module_bays("rb-vc-replace-second", ["Slot 1"])
        device.serial = "RB-VC-REPLACE-2"
        device.save()
        make_virtual_chassis("rb-vc-replace-vc", first, device)
        seed_mapping(device, "default", own=87)
        installed = install_module(device, "Slot 1", "RB-VC-REPLACE-OLD")
        new_type = _template_type("RB-VC-REPLACE-NEW", "Te1/1/1")
        ConsolePortTemplate.objects.create(module_type=new_type, name="Con1")
        standalone = make_interface(device, "Te1/1/1")
        console = ConsolePort.objects.create(device=device, name="Con1")
        inventory = stack_inventory([_row(new_type.model, "Slot 1")], [first, device], on_member={ENT_INDEX: 2})
        seed_module_rows(device, inventory, librenms_id=87)
        _action, fields = rendered_modal_form(device, ENT_INDEX, "replace-module")
        user = make_user_with_perms(
            "rb-vc-replace-user",
            [
                ("view", Device),
                ("view", ModuleBay),
                ("view", ModuleType),
                ("add", Module),
                ("change", Module),
                ("delete", Module),
                ("add", Interface),
                ("change", Interface),
                ("delete", Interface),
            ],
        )
        # The console port only while its device has Te1/1/1: the rename of the adopted interface ends that.
        user = grant(user, "change", ConsolePort, constraints={"device__interfaces__name": "Te1/1/1"})

        request, queued = _post(ReplaceModuleView, device, fields, user, live_librenms)

        standalone.refresh_from_db()
        console.refresh_from_db()
        assert (standalone.name, standalone.module_id, console.module_id) == ("Te1/1/1", None, None)
        assert Module.objects.filter(pk=installed.pk).exists()
        assert not Module.objects.filter(module_type=new_type).exists()
        assert not _updates(console).exists()
        assert not {("interface", standalone.pk), ("consoleport", console.pk)} & queued
        assert message_texts(request, "error") == [MODULE_WRITE_OUTSIDE_SCOPE]

    def test_a_rename_of_a_generated_interface_is_checked_at_the_end_of_the_install(self, live_librenms):
        from dcim.models import Interface, Module

        device = self._member("rb-vc-generated")
        module_type = _template_type("RB-VC-GENERATED-CARD", "Te1/1/1", "Te1/1/2")
        # Te1/1/1 only while its device has Te1/1/2: the rename of Te1/1/2 after Te1/1/1 ends that.
        user = _install_user("rb-vc-generated", [{"name": "Te2/1/2"}, {"device__interfaces__name": "Te1/1/2"}])

        request, _queued = _carrier_install(device, module_type, user, live_librenms)

        assert not Module.objects.filter(device=device).exists()
        assert not Interface.objects.filter(device=device).exists()
        assert messages.ERROR in _levels(request)
        assert messages.SUCCESS not in _levels(request)

    def test_a_rename_that_makes_netbox_rename_a_channel_child_out_of_the_change_scope_refuses_the_install(
        self, live_librenms, django_capture_on_commit_callbacks
    ):
        from dcim.models import Interface, Module

        if not hasattr(Interface, "channels"):
            pytest.skip("NetBox before 4.7 has no channelized interfaces")
        device = self._member("rb-vc-channels")
        module_type = _template_type("RB-VC-CHANNELS-CARD", "Te1/1/1")
        parent = make_interface(device, "Te1/1/1")
        parent.channels = 4
        parent.save()
        child = Interface.objects.create(
            device=device, name="Te1/1/1:1", parent=parent, channel_id=1, type="1000base-t"
        )
        # Every interface but a channel child: NetBox renames the child of the renamed parent after the commit.
        user = _install_user("rb-vc-channels", {"channel_id__isnull": True})

        with django_capture_on_commit_callbacks(execute=True):
            request, queued = _carrier_install(device, module_type, user, live_librenms)

        parent.refresh_from_db()
        child.refresh_from_db()
        assert (parent.name, parent.module_id, child.name) == ("Te1/1/1", None, "Te1/1/1:1")
        assert not Module.objects.filter(device=device).exists()
        assert not {("interface", parent.pk), ("interface", child.pk)} & queued
        assert messages.ERROR in _levels(request)
        assert messages.SUCCESS not in _levels(request)

    def test_a_rolled_back_rename_is_not_checked_at_the_end_of_the_install(self, live_librenms):
        from dcim.models import Interface, Module, ModuleBayTemplate

        from netbox_librenms_plugin.tests.view_test_helpers import stack_inventory
        from netbox_librenms_plugin.views.sync.modules import InstallBranchView

        first = make_device("rb-vc-undo-first", serial="RB-VC-UNDO-1")
        device = make_device_with_module_bays("rb-vc-undo-second", ["Slot 1"], serial="RB-VC-UNDO-2")
        vc = make_virtual_chassis("rb-vc-undo-vc", first, device)
        # The member at position 2 is the chassis master, so it holds the mapping of every member.
        vc.master = device
        vc.save()
        device.refresh_from_db()
        seed_mapping(device, "default", own=86)
        card = _template_type("RB-VC-UNDO-CARD", "Te1/1/1")
        ModuleBayTemplate.objects.create(module_type=card, name="Sub 1")
        sub = make_module_type("RB-VC-UNDO-SUB")
        child = _row(sub.model, "Sub 1", entPhysicalIndex=ENT_INDEX + 1, entPhysicalContainedIn=ENT_INDEX)
        inventory = stack_inventory([_row(card.model, "Slot 1"), child], [first, device], on_member={ENT_INDEX: 2})
        seed_module_rows(device, inventory, librenms_id=86)
        _action, fields = rendered_module_form(render_module_tab(device), "install-branch", ENT_INDEX)
        # The generated name only while its module has an empty bay: the rename rolls back, the sub install fills it.
        user = _install_user(
            "rb-vc-undo", {"name__startswith": "Te1/", "module__modulebays__installed_module__isnull": True}
        )

        request, _queued = _post(InstallBranchView, device, fields, user, live_librenms)

        assert set(Module.objects.filter(device=device).values_list("module_type", flat=True)) == {card.pk, sub.pk}
        assert Interface.objects.get(device=device, module__module_type=card).name == "Te1/1/1"
        assert _levels(request) == [messages.SUCCESS]


def test_a_row_savepoint_whose_release_fails_records_no_row(monkeypatch):
    from dcim.models import Interface
    from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections

    from netbox_librenms_plugin.interface_sync import collect_component_writes, component_row_savepoint

    interface = make_interface(make_device("rb-release-fails"), "Te1/1/1")
    connection = connections[DEFAULT_DB_ALIAS]
    release = connection.savepoint_commit
    calls = []

    def fail_once(sid):
        calls.append(sid)
        if len(calls) == 1:
            raise DatabaseError("release failed")
        return release(sid)

    with collect_component_writes(None) as writes:
        with pytest.raises(DatabaseError, match="release failed"):
            with component_row_savepoint():
                interface.description = "changed"
                interface.save()
                # Only the release of this savepoint fails.
                monkeypatch.setattr(connection, "savepoint_commit", fail_once)

    assert calls
    assert Interface not in writes.written


class TestUpdateModuleInterface:
    """The Update Interface action binds the row's port and adopts the standalone template interfaces."""

    @staticmethod
    def _update(tag, live_librenms, port_id=None):
        from dcim.models import Device, Interface, InterfaceTemplate, Module

        from netbox_librenms_plugin.views.sync.modules import UpdateModuleInterfaceView

        device = make_device_with_module_bays(tag, ["Slot 1"])
        seed_mapping(device, "default", own=82)
        module = install_module(device, "Slot 1", f"{tag.upper()}-CARD", serial=f"SN-{tag.upper()}")
        # Added after the install, so the interface stays standalone and the module may adopt it.
        InterfaceTemplate.objects.create(module_type=module.module_type, name="Gi0/1", type="1000base-t")
        standalone = make_interface(device, "Gi0/1")
        seed_module_rows(
            device,
            [_row(module.module_type.model, "Slot 1", entPhysicalSerialNum=module.serial)],
            librenms_id=82,
            bound_ports=[(ENT_INDEX, port_id, "Gi0/1")] if port_id is not None else (),
        )
        _action, fields = rendered_module_form(render_module_tab(device), "update-module-interface", ENT_INDEX)
        user = make_user_with_perms(f"{tag}-user", [("view", Device), ("view", Module)])
        user = grant(user, "change", Interface, constraints={"module__isnull": True})
        request, queued = _post(UpdateModuleInterfaceView, device, fields, user, live_librenms)
        standalone.refresh_from_db()
        return request, queued, standalone, stored_mapping_for_test(standalone)

    def test_a_bind_out_of_the_change_scope_is_rolled_back(self, live_librenms):
        request, queued, interface, mapping = self._update("rb-bind", live_librenms, port_id=8201)

        assert interface.module_id is None
        assert mapping is None or "default" not in mapping
        assert not _updates(interface).exists()
        assert ("interface", interface.pk) not in queued
        assert messages.WARNING in _levels(request)
        assert messages.SUCCESS not in _levels(request)

    def test_an_adoption_out_of_the_change_scope_keeps_the_bind_of_the_module_interface(self, live_librenms):
        from dcim.models import Device, Interface, InterfaceTemplate, Module

        from netbox_librenms_plugin.server_mappings import read_mapping
        from netbox_librenms_plugin.views.sync.modules import UpdateModuleInterfaceView

        device = make_device_with_module_bays("rb-bind-adopt", ["Slot 1"])
        seed_mapping(device, "default", own=84)
        module = install_module(device, "Slot 1", "RB-BIND-ADOPT-CARD", serial="SN-RB-BIND-ADOPT")
        InterfaceTemplate.objects.create(module_type=module.module_type, name="Gi0/1", type="1000base-t")
        InterfaceTemplate.objects.create(module_type=module.module_type, name="Gi0/2", type="1000base-t")
        bound = Interface.objects.create(device=device, module=module, name="Gi0/1", type="1000base-t")
        standalone = make_interface(device, "Gi0/2")
        rows = [_row(module.module_type.model, "Slot 1", entPhysicalSerialNum=module.serial)]
        seed_module_rows(device, rows, librenms_id=84, bound_ports=[(ENT_INDEX, 8401, "Gi0/1")])
        _action, fields = rendered_module_form(render_module_tab(device), "update-module-interface", ENT_INDEX)
        user = make_user_with_perms("rb-bind-adopt-user", [("view", Device), ("view", Module)])
        user = grant(user, "change", Interface, constraints=[{"module__isnull": True}, {"name": "Gi0/1"}])

        request, queued = _post(UpdateModuleInterfaceView, device, fields, user, live_librenms)

        bound.refresh_from_db()
        standalone.refresh_from_db()
        assert read_mapping(bound).own_id("default") == 8401
        assert standalone.module_id is None
        assert not _updates(standalone).exists()
        assert ("interface", standalone.pk) not in queued
        assert sorted(_levels(request)) == [messages.SUCCESS, messages.WARNING]

    def test_an_adoption_that_moves_the_bound_port_out_of_the_change_scope_rolls_back_the_bind(self, live_librenms):
        from dcim.models import Device, Interface, InterfaceTemplate, Module

        from netbox_librenms_plugin.views.sync.modules import UpdateModuleInterfaceView

        device = make_device_with_module_bays("rb-lag-adopt", ["Slot 1"])
        seed_mapping(device, "default", own=85)
        module = install_module(device, "Slot 1", "RB-LAG-ADOPT-CARD", serial="SN-RB-LAG-ADOPT")
        InterfaceTemplate.objects.create(module_type=module.module_type, name="Gi0/1", type="1000base-t")
        InterfaceTemplate.objects.create(module_type=module.module_type, name="Po1", type="lag")
        lag = Interface.objects.create(device=device, name="Po1", type="lag")
        port = Interface.objects.create(device=device, module=module, name="Gi0/1", type="1000base-t", lag=lag)
        rows = [_row(module.module_type.model, "Slot 1", entPhysicalSerialNum=module.serial)]
        seed_module_rows(device, rows, librenms_id=85, bound_ports=[(ENT_INDEX, 8501, "Gi0/1")])
        _action, fields = rendered_module_form(render_module_tab(device), "update-module-interface", ENT_INDEX)
        user = make_user_with_perms("rb-lag-adopt-user", [("view", Device), ("view", Module)])
        # The LAG by its pk, and a port only while its LAG is standalone: the adoption of the LAG ends that.
        user = grant(user, "change", Interface, constraints=[{"pk": lag.pk}, {"lag__module__isnull": True}])

        request, queued = _post(UpdateModuleInterfaceView, device, fields, user, live_librenms)

        lag.refresh_from_db()
        port.refresh_from_db()
        assert lag.module_id is None
        assert "default" not in (stored_mapping_for_test(port) or {})
        assert not _updates(port).exists()
        assert not _updates(lag).exists()
        assert not {("interface", port.pk), ("interface", lag.pk)} & queued
        assert _levels(request) == [messages.ERROR]

    def test_an_adoption_out_of_the_change_scope_is_rolled_back(self, live_librenms):
        request, queued, interface, _mapping = self._update("rb-template-adopt", live_librenms)

        assert interface.module_id is None
        assert not _updates(interface).exists()
        assert ("interface", interface.pk) not in queued
        assert messages.WARNING in _levels(request)
        assert messages.SUCCESS not in _levels(request)


def test_a_serial_update_out_of_the_change_scope_is_refused(live_librenms):
    from dcim.models import Device, Module

    from netbox_librenms_plugin.views.sync.modules import UpdateModuleSerialView

    device = make_device_with_module_bays("rb-serial", ["Slot 1"])
    seed_mapping(device, "default", own=83)
    module = install_module(device, "Slot 1", "RB-SERIAL-CARD", serial="OLD-1")
    seed_module_rows(device, [_row(module.module_type.model, "Slot 1", entPhysicalSerialNum="NEW-1")], librenms_id=83)
    _action, fields = rendered_module_form(render_module_tab(device), "update-module-serial", ENT_INDEX)
    user = make_user_with_perms("rb-serial-user", [("view", Device)])
    user = grant(user, "change", Module, constraints={"serial__startswith": "OLD-"})

    request, queued = _post(UpdateModuleSerialView, device, fields, user, live_librenms)

    module.refresh_from_db()
    assert module.serial == "OLD-1"
    assert not _updates(module).exists()
    assert ("module", module.pk) not in queued
    assert messages.ERROR in _levels(request)


def test_an_interface_type_change_out_of_the_change_scope_drops_its_event(live_librenms):
    from dcim.models import Device, Interface, InterfaceTemplate, Module

    from netbox_librenms_plugin.views.sync.modules import ApplyModuleInterfaceTypesView

    device = make_device_with_module_bays("rb-type", ["Slot 1"])
    module = install_module(device, "Slot 1", "RB-TYPE-CARD")
    InterfaceTemplate.objects.create(module_type=module.module_type, name="Gi0/1", type="10gbase-x-sfpp")
    interface = Interface.objects.create(device=device, module=module, name="Gi0/1", type="1000base-t")
    user = make_user_with_perms("rb-type-user", [("view", Device), ("view", Module)])
    user = grant(user, "change", Interface, constraints={"type": "1000base-t"})
    data = {
        "server_key": "default",
        "module_id": str(module.pk),
        "interface_id": [str(interface.pk)],
        f"current_type_{interface.pk}": "1000base-t",
        f"template_type_{interface.pk}": "10gbase-x-sfpp",
    }

    request, queued = _post(ApplyModuleInterfaceTypesView, device, data, user, live_librenms)

    interface.refresh_from_db()
    assert interface.type == "1000base-t"
    assert not _updates(interface).exists()
    assert ("interface", interface.pk) not in queued
    assert messages.ERROR in _levels(request)


@pytest.mark.parametrize("interface_view", [False, True], ids=["no-interface-view", "interface-view"])
def test_a_type_change_that_moves_an_updated_interface_out_of_the_change_scope_is_refused(
    live_librenms, interface_view
):
    from dcim.models import Device, Interface, InterfaceTemplate, Module

    from netbox_librenms_plugin.views.sync.modules import ApplyModuleInterfaceTypesView

    device = make_device_with_module_bays(f"rb-type-bridge-{interface_view}", ["Slot 1"])
    module = install_module(device, "Slot 1", f"RB-TYPE-BRIDGE-CARD-{interface_view}")
    for name in ("Gi0/1", "Gi0/2"):
        InterfaceTemplate.objects.create(module_type=module.module_type, name=name, type="10gbase-x-sfpp")
    bridge = Interface.objects.create(device=device, module=module, name="Gi0/2", type="1000base-t")
    port = Interface.objects.create(device=device, module=module, name="Gi0/1", type="1000base-t", bridge=bridge)
    user = make_user_with_perms(f"rb-type-bridge-user-{interface_view}", [("view", Device), ("view", Module)])
    # The bridge by its pk, and the port only while its bridge keeps its type: the bridge's later write ends that.
    user = grant(user, "change", Interface, constraints=[{"pk": bridge.pk}, {"bridge__type": "1000base-t"}])
    if interface_view:
        user = grant(user, "view", Interface)
    data = {
        "server_key": "default",
        "module_id": str(module.pk),
        "interface_id": [str(port.pk), str(bridge.pk)],
    }
    for interface in (port, bridge):
        data[f"current_type_{interface.pk}"] = "1000base-t"
        data[f"template_type_{interface.pk}"] = "10gbase-x-sfpp"

    request, queued = _post(ApplyModuleInterfaceTypesView, device, data, user, live_librenms)

    port.refresh_from_db()
    bridge.refresh_from_db()
    assert (port.type, bridge.type) == ("1000base-t", "1000base-t")
    assert not _updates(port).exists()
    assert not _updates(bridge).exists()
    assert not {("interface", port.pk), ("interface", bridge.pk)} & queued
    assert _levels(request) == [messages.ERROR]
    # The refusal names the port only to a user who may view it.
    (text,) = [str(message.message) for message in messages.get_messages(request)]
    assert (port.name in text) is interface_view, text


def _changes(obj):
    from core.models import ObjectChange
    from django.contrib.contenttypes.models import ContentType

    return ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(obj), changed_object_id=obj.pk
    )


def _response_levels(response):
    return [m.level for m in messages.get_messages(response.wsgi_request)]


# Transactional: the cable sync commits each row through run_transaction, which keeps the events only on a commit.
@transactional_db_with_all_apps()
def test_a_cable_tag_that_moves_the_cable_out_of_the_change_scope_is_rolled_back(flushed_events):
    from dcim.models import Cable, ConsolePort, ConsoleServerPort, Device
    from django.test import Client

    from netbox_librenms_plugin.tests.test_cable_resync import untagged_serial_cable

    _port, cable, _admin, url, data = untagged_serial_cable("rb-cable-tag")
    user = make_user_with_perms(
        "rb-cable-tag-user",
        [("view", Device), ("view", Cable), ("add", Cable), ("view", ConsoleServerPort), ("view", ConsolePort)],
    )
    user = grant(user, "change", ConsoleServerPort)
    user = grant(user, "change", ConsolePort)
    user = grant(user, "change", Cable, constraints={"tags__isnull": True})
    client = Client()
    client.force_login(user)

    response = client.post(url, data=data)

    assert response.status_code == 302
    assert not cable.tags.exists()
    assert not _changes(cable).exists()
    assert ("cable", cable.pk) not in flushed_events
    assert _response_levels(response) == [messages.ERROR]


@transactional_db_with_all_apps()
@pytest.mark.usefixtures("breakout_server")
def test_a_breakout_extend_that_moves_the_cable_out_of_the_change_scope_is_rolled_back(flushed_events):
    from dcim.models import Cable, Interface
    from django.urls import reverse

    from netbox_librenms_plugin.tests.test_cable_breakout import _Breakout, _constrained_user
    from netbox_librenms_plugin.tests.test_cable_overwrite import _rendered_sync_data

    if not hasattr(Interface, "channel_id"):
        pytest.skip("NetBox before 4.7 has no channel interfaces")
    setup = _Breakout("rb-extend")
    setup.seed(setup.row(1), setup.row(2))
    setup.sync(1)
    cable = setup.parent_cable()
    logged = _changes(cable).count()
    flushed_events.clear()
    # The save of the extend moves last_updated past this bound, so the saved cable leaves the grant.
    setup.client.force_login(
        _constrained_user("rb-extend-user", cable_change={"last_updated__lte": cable.last_updated.isoformat()})
    )
    data = _rendered_sync_data(setup.client, setup.device, "102")

    response = setup.client.post(
        reverse("plugins:netbox_librenms_plugin:sync_device_cables", args=[setup.device.pk]), data
    )

    assert response.status_code == 302
    assert setup.b_side(Cable.objects.get(pk=cable.pk)) == [(1, setup.far_ends[0])]
    assert _changes(cable).count() == logged
    assert ("cable", cable.pk) not in flushed_events
    assert messages.ERROR in _response_levels(response)


def test_a_rebind_that_moves_the_interface_out_of_the_change_scope_is_rolled_back(client, settings, flushed_events):
    from dcim.models import Device, Interface

    from netbox_librenms_plugin.tests.conftest import configure_default_librenms_server
    from netbox_librenms_plugin.tests.test_interface_name_owner_rebind import (
        HOST_PORT,
        STALE_PORT,
        _binding,
        _bound_interface,
        _device,
        _port,
        _rebind,
        _seed,
    )

    configure_default_librenms_server(settings)
    device = _device("rb-rebind")
    interface = _bound_interface(device, "eth0", STALE_PORT)
    _seed(device, [_port(HOST_PORT, "eth0")])
    user = make_user_with_perms("rb-rebind-user", [("view", Device), ("view", Interface)])
    # The grant names the stored mapping on purpose: the rebind writes only the mapping.
    binding = {"custom_field_data__librenms_id__default": STALE_PORT}  # nosemgrep: no-stored-mapping-access-orm
    user = grant(user, "change", Interface, constraints=binding)
    client.force_login(user)

    response = _rebind(client, device, HOST_PORT)

    assert _binding(interface) == STALE_PORT
    assert not _updates(interface).exists()
    assert ("interface", interface.pk) not in flushed_events
    assert _response_levels(response) == [messages.ERROR]


@pytest.mark.usefixtures("servers")
class TestServerMappingWrites:
    """The mapping views of a Device write only its mapping, which a grant constraint can still name on purpose."""

    @staticmethod
    def _owner(tag, constraints):
        from dcim.models import Device

        owner = make_device(
            tag, librenms_cf={"primary": 13601, "secondary": 13602, "retired": 13603, "_preferred_server": "primary"}
        )
        return owner, make_user_with_perms(f"{tag}-user", [("change", Device)], constraints=constraints)

    def test_a_removal_that_moves_the_device_out_of_the_change_scope_is_rolled_back(self, client, flushed_events):
        from django.urls import reverse

        has_retired = {"custom_field_data__librenms_id__has_key": "retired"}  # nosemgrep: no-stored-mapping-access-orm
        owner, user = self._owner("rb-mapping-remove", has_retired)
        before = stored_mapping_for_test(owner)
        client.force_login(user)

        response = client.post(
            reverse("plugins:netbox_librenms_plugin:remove_server_mapping", args=[owner.pk]),
            {"object_type": "device", "server_key": "retired"},
        )

        assert response.status_code == 302
        owner.refresh_from_db()
        assert stored_mapping_for_test(owner) == before
        assert not _updates(owner).exists()
        assert ("device", owner.pk) not in flushed_events
        assert _response_levels(response) == [messages.ERROR]

    def test_a_preference_that_moves_the_device_out_of_the_change_scope_is_rolled_back(self, client, flushed_events):
        from netbox_librenms_plugin.tests.test_object_server_preference import _preference_url

        preferred = "custom_field_data__librenms_id___preferred_server"  # nosemgrep: no-stored-mapping-access-orm
        prefers_primary = {preferred: "primary"}  # nosemgrep: no-stored-mapping-access-orm
        owner, user = self._owner("rb-mapping-prefer", prefers_primary)
        before = stored_mapping_for_test(owner)
        client.force_login(user)

        response = client.post(_preference_url(owner), {"object_type": "device", "server_key": "secondary"})

        assert response.status_code == 302
        owner.refresh_from_db()
        assert stored_mapping_for_test(owner) == before
        assert not _updates(owner).exists()
        assert ("device", owner.pk) not in flushed_events
        assert _response_levels(response) == [messages.ERROR]
