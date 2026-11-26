"""Real owner locks and stale topology checks for participating module writers."""

import re

import pytest
from netbox_librenms_plugin.tests.conftest import (
    install_module,
    make_device_with_module_bays,
    make_module_type,
    transactional_db_with_all_apps,
)


@transactional_db_with_all_apps()
@pytest.mark.parametrize("change", ["child-created", "child-removed", "bay", "parent", "device", "serial"])
def test_owner_refuses_changed_membership_or_topology(change):
    from dcim.models import Module, ModuleBay
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
    from netbox_librenms_plugin.tests.lock_conflict_helpers import commit_row_change, second_connection

    source = make_device_with_module_bays("owner-topology-source", ["Slot 1", "Slot 2"])
    other = make_device_with_module_bays("owner-topology-other", ["Slot 1"])
    root = install_module(source, "Slot 1", "OWNER-ROOT", serial="ROOT123", child_bays=("Sub 1", "Sub 2"))
    child = install_module(source, "Sub 1", "OWNER-CHILD", parent_module=root)
    second_bay = ModuleBay.objects.get(module=root, name="Sub 2")
    observed = observe_module_write(subtree_roots=[root.pk])

    # Native saves/deletes include the real counter and membership side effects.
    if change == "child-created":
        install_module(source, "Sub 2", "OWNER-NEW-CHILD", parent_module=root)
    elif change == "child-removed":
        child.delete()
    else:
        model, row, fields = {
            "bay": (Module, child, {"module_bay_id": second_bay.pk}),
            "parent": (ModuleBay, child.module_bay, {"module_id": None}),
            "device": (Module, child, {"device_id": other.pk}),
            "serial": (Module, child, {"serial": "CHANGED123"}),
        }[change]
        with second_connection() as peer:
            commit_row_change(peer, model, row.pk, fields)

    with transaction.atomic(), pytest.raises(ValidationError, match="changed"):
        lock_module_write(observed, incoming=["NEW123"])
    assert Module.objects.filter(pk=root.pk).exists()


@transactional_db_with_all_apps()
def test_a_child_committed_before_the_topology_read_refuses_the_observation(monkeypatch):
    """A child that the subtree read missed but the topology holds would move without its serial claim."""
    from dcim.models import Module
    from django.core.exceptions import ValidationError

    from netbox_librenms_plugin import module_writes

    source = make_device_with_module_bays("owner-late-child", ["Slot 1"])
    root = install_module(source, "Slot 1", "LATE-ROOT", serial="ROOT123", child_bays=("Sub 1",))
    original = module_writes._topology

    def commit_child_first(device_ids):
        # The interleaving point: another writer commits a child after the subtree read.
        if not Module.objects.filter(module_bay__module=root).exists():
            install_module(source, "Sub 1", "LATE-CHILD", serial="LATE123", parent_module=root)
        return original(device_ids)

    monkeypatch.setattr(module_writes, "_topology", commit_child_first)

    with pytest.raises(ValidationError, match="changed"):
        module_writes.observe_module_write(subtree_roots=[root.pk])


@transactional_db_with_all_apps()
def test_owner_locks_complete_destinations_in_pk_order_before_downstream_rows():
    from django.core.exceptions import ValidationError
    from django.db import connection, transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write

    first = make_device_with_module_bays("owner-order-first", ["Slot 1"])
    second = make_device_with_module_bays("owner-order-second", ["Slot 1"])
    module = install_module(first, "Slot 1", "OWNER-ORDER", serial="")
    observed = observe_module_write(device_ids=[second.pk, first.pk], module_ids=[module.pk])
    operations = []
    # Every row lock strength and every write counts as a downstream operation.
    downstream = re.compile(r"\bFOR (?:UPDATE|NO KEY UPDATE|SHARE|KEY SHARE)\b|^\s*(?:INSERT|UPDATE|DELETE)\b")

    def record(execute, sql, params, many, context):
        if downstream.search(sql):
            operations.append(sql)
        return execute(sql, params, many, context)

    with transaction.atomic(), connection.execute_wrapper(record):
        scope = lock_module_write(observed)
        assert sorted(scope.devices) == sorted([first.pk, second.pk])
        assert re.search(r'FROM "dcim_device" .*ORDER BY 1 ASC FOR NO KEY UPDATE', operations[0])
        assert sum('FROM "dcim_device"' in sql for sql in operations) == 1
        with pytest.raises(ValidationError):
            scope.require_devices([max(scope.devices) + 1000])


@transactional_db_with_all_apps()
def test_owner_locks_allow_a_writer_on_an_unrelated_device_to_finish():
    from dcim.models import Device
    from django.db import transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
    from netbox_librenms_plugin.tests.lock_conflict_helpers import lock_row, lock_timeout, second_connection

    busy = make_device_with_module_bays("owner-unrelated-busy", ["Slot 1"])
    available = make_device_with_module_bays("owner-unrelated-free", ["Slot 1"])
    observed = observe_module_write(device_ids=[available.pk])
    with second_connection() as peer:
        lock_row(peer, Device, busy.pk)
        with transaction.atomic(), lock_timeout(100):
            scope = lock_module_write(observed, incoming=["UNRELATED123"])
            installed = install_module(scope.devices[available.pk], "Slot 1", "OWNER-FREE")
    assert installed.device_id == available.pk


@transactional_db_with_all_apps()
def test_even_a_serialless_owner_requires_a_transaction():
    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write

    observed = observe_module_write()
    with pytest.raises(RuntimeError, match="transaction"):
        lock_module_write(observed)


@transactional_db_with_all_apps()
def test_opposite_bulk_destinations_commit_one_complete_batch_without_a_lock_cycle():
    from functools import partial
    from threading import Barrier

    from dcim.models import Module
    from django.core.exceptions import ValidationError
    from django.db import close_old_connections, connection, transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write
    from netbox_librenms_plugin.tests.conftest import run_in_threads

    devices = [
        make_device_with_module_bays("bulk-owner-first", ["Slot 1"]),
        make_device_with_module_bays("bulk-owner-second", ["Slot 1"]),
    ]
    modules = [install_module(device, "Slot 1", f"BULK-OWNER-{index}") for index, device in enumerate(devices)]
    start = Barrier(2, timeout=10)

    def batch(index):
        close_old_connections()
        try:
            order = modules if index == 0 else list(reversed(modules))
            observed = observe_module_write(
                device_ids=[module.device_id for module in order], module_ids=[module.pk for module in order]
            )
            incoming = [f"BULK-{index}-{module.pk}" for module in order]
            start.wait()
            try:
                with transaction.atomic():
                    lock_module_write(observed, incoming=incoming)
                    for module, serial in zip(order, incoming, strict=True):
                        locked = Module.objects.select_for_update().get(pk=module.pk)
                        locked.serial = serial
                        locked.save(update_fields=["serial"])
                return "committed"
            except ValidationError:
                return "stale"
        finally:
            connection.close()

    results = run_in_threads(partial(batch, 0), partial(batch, 1), barriers=(start,), timeout=30)
    assert sorted(results) == ["committed", "stale"]
    prefixes = {
        serial.rsplit("-", 1)[0]
        for serial in Module.objects.filter(pk__in=[module.pk for module in modules]).values_list("serial", flat=True)
    }
    assert len(prefixes) == 1, "a stale multi-Device batch must leave no partial writes"


@transactional_db_with_all_apps()
@pytest.mark.parametrize("selection", ["module_ids", "subtree_roots"])
def test_observation_refuses_a_requested_module_deleted_before_the_observation(selection):
    """A view can retain an instance that a concurrent native delete has removed."""
    from django.core.exceptions import ValidationError

    from netbox_librenms_plugin.module_writes import observe_module_write

    device = make_device_with_module_bays("owner-already-removed", ["Slot 1"])
    module = install_module(device, "Slot 1", "OWNER-REMOVED")
    module_pk = module.pk
    module.delete()
    with pytest.raises(ValidationError, match="changed"):
        observe_module_write(device_ids=[device.pk], **{selection: [module_pk]})


@transactional_db_with_all_apps()
def test_a_creation_scope_refuses_unplanned_or_incremental_type_claims():
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from netbox_librenms_plugin.module_writes import lock_module_write, observe_module_write

    device = make_device_with_module_bays("type-scope-complete", ["Slot 1"])
    planned = make_module_type("TYPE-SCOPE-PLANNED")
    unplanned = make_module_type("TYPE-SCOPE-UNPLANNED")
    with transaction.atomic():
        scope = lock_module_write(observe_module_write(device_ids=[device.pk])).lock_module_types([planned.pk])
        scope.require_module_types([planned.pk])
        with pytest.raises(ValidationError, match="changed"):
            scope.require_module_types([unplanned.pk])
        with pytest.raises(RuntimeError, match="complete type set once"):
            scope.lock_module_types([unplanned.pk])
        with pytest.raises(RuntimeError, match="complete type set once"):
            scope.lock_template_type("module_type", planned.pk)


@transactional_db_with_all_apps()
def test_a_batch_claims_each_json_number_serial_by_its_text():
    """JSON 123 and 123.0 are one Python key but two stored serials, so a writer of either one waits for the batch."""
    from dcim.models import Module
    from django.db import transaction

    from netbox_librenms_plugin.serial_identity import _LOCK_PREFIX, SerialRules, assignment_lock
    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection
    from netbox_librenms_plugin.utils import advisory_lock_key

    free = []
    with transaction.atomic():
        assignment_lock([123, 123.0], model=Module, rules=SerialRules.load())
        with second_connection() as other, other.cursor() as cursor:
            for text in ("123", "123.0"):
                identity = f"{_LOCK_PREFIX}:{Module._meta.label_lower}:{text}"
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [advisory_lock_key(identity)])
                free.append(cursor.fetchone()[0])

    assert free == [False, False]
