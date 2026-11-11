"""Request-level coverage for the sync page form that creates and edits an object server mapping."""

from collections import defaultdict
from contextlib import ExitStack
from itertools import count
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

from netbox_librenms_plugin.identity_rule import REFUSALS, Reason
from netbox_librenms_plugin.models import LibreNMSSettings
from netbox_librenms_plugin.tests.conftest import (
    configure_librenms_servers,
    ip_on,
    make_device,
    make_interface,
    make_superuser,
    make_virtual_chassis_members,
    make_vm,
    transactional_db_with_all_apps,
)
from netbox_librenms_plugin.tests.mapping_fixtures import (
    mapping_summary,
    seed_malformed_entry,
    seed_mapping,
    seed_mapping_row,
    seed_quarantined,
    seed_stored_mapping,
    stored_mapping_for_test,
)
from netbox_librenms_plugin.tests.mock_librenms_server import librenms_mock_server
from netbox_librenms_plugin.tests.view_test_helpers import grant, make_user_with_perms
from netbox_librenms_plugin.transactions import TRY_AGAIN_MESSAGE

_names = count()
EDITOR_FORM = "librenms-mapping-edit-"


@pytest.fixture
def servers(settings, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with ExitStack() as stack:
        primary = stack.enter_context(librenms_mock_server())
        secondary = stack.enter_context(librenms_mock_server())
        configure_librenms_servers(
            settings,
            {
                key: {"display_name": f"{key.title()} LibreNMS", "librenms_url": server.url, "api_token": "edit-token"}
                for key, server in (("primary", primary), ("secondary", secondary))
            },
        )
        LibreNMSSettings.objects.update_or_create(pk=1, defaults={"selected_server": "primary"})
        # LibreNMS knows each ID that a test types into the editor.
        for server in (primary, secondary):
            for device_id in range(14000, 14610):
                _register_device(server, device_id, f"librenms-{device_id}")
        yield SimpleNamespace(primary=primary, secondary=secondary)


class _EditorForms(HTMLParser):
    """Collect the fields of each editor form, also the fields that join a form through ``form=``."""

    def __init__(self):
        super().__init__()
        self.forms = defaultdict(lambda: {"action": None, "fields": {}})
        self._form = None
        self._select = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and attrs.get("id", "").startswith(EDITOR_FORM):
            self._form = attrs["id"]
            self.forms[self._form]["action"] = attrs["action"]
        elif tag in ("input", "select") and "name" in attrs:
            owner = attrs.get("form") or self._form
            if not (owner or "").startswith(EDITOR_FORM):
                return
            self.forms[owner]["fields"][attrs["name"]] = attrs.get("value", "")
            if tag == "select":
                self._select = (owner, attrs["name"])
        elif tag == "option" and self._select is not None and "selected" in attrs:
            owner, name = self._select
            self.forms[owner]["fields"][name] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._select = None


def _sync_url(obj):
    name = "vm_librenms_sync" if obj._meta.model_name == "virtualmachine" else "device_librenms_sync"
    return reverse(f"plugins:netbox_librenms_plugin:{name}", args=[obj.pk])


def _editor_forms(client, obj, **query):
    """Render the sync page and return the editor form of each server: ``{server_key: (action, fields)}``."""
    response = client.get(_sync_url(obj), query)
    assert response.status_code == 200
    parser = _EditorForms()
    parser.feed(response.content.decode())
    return {form["fields"]["server_key"]: (form["action"], form["fields"]) for form in parser.forms.values()}


def _submit(client, obj, server_key, **values):
    """Post the rendered editor form of *server_key* with *values* typed into it."""
    action, fields = _editor_forms(client, obj)[server_key]
    return client.post(action, {**fields, **values})


def _messages(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def _change_records(obj):
    from core.models import ObjectChange
    from django.contrib.contenttypes.models import ContentType

    return ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(type(obj)), changed_object_id=obj.pk
    ).count()


def _apply_confirmation(client, response):
    """Post the token of the confirmation that the editor rendered, as its plain form does."""
    from netbox_librenms_plugin.confirmation_intent import FIELD

    assert response.status_code == 200, _messages(response)
    context = response.context
    return client.post(context["action_url"], {"server_key": context["server_key"], FIELD: [context["token"]]})


def _post(client, obj, **data):
    """Post to the editor directly, as a hand-made request does."""
    url = reverse("plugins:netbox_librenms_plugin:edit_server_mapping", args=[obj.pk])
    return client.post(url, {"object_type": obj._meta.model_name, "server_key": "primary", **data})


@pytest.mark.django_db
@pytest.mark.parametrize("make_target", [make_device, make_vm], ids=["device", "vm"])
def test_the_form_creates_a_mapping_on_a_server_with_none(client, servers, make_target):
    target = make_target(f"edit-create-{make_target.__name__}")
    client.force_login(make_superuser("edit-create-writer"))
    records = _change_records(target)

    response = _submit(client, target, "secondary", own_id="14001")

    assert response.status_code == 302
    assert response.url == f"{_sync_url(target)}?tab=interfaces&server_key=secondary"
    target.refresh_from_db()
    assert mapping_summary(target) == {"secondary": {"own": 14001}}
    assert _change_records(target) == records + 1


def _set_oob_ip(device, address="192.0.2.77"):
    device.oob_ip = ip_on(device, f"{address}/32", "mgmt-oob")
    device.save()


@pytest.mark.django_db
@pytest.mark.parametrize("own", [None, 14002], ids=["create", "relink"])
def test_an_id_that_answers_at_the_oob_address_of_a_chassis_member_is_no_host(client, servers, own):
    """The new ID is the controller of another member; a stored link would be trusted from then on."""
    _chassis, (master, member) = make_virtual_chassis_members(f"edit-controller-{own}")
    _set_oob_ip(member)
    if own is not None:
        seed_mapping(master, "primary", own=own)
    servers.primary.register_device_row(14003, 14003, ip="192.0.2.77")
    client.force_login(make_superuser("edit-controller-writer"))

    response = _submit(client, master, "primary", own_id="14003")

    assert _messages(response) == [REFUSALS[Reason.OWN_CONTROLLER_ADDRESS]]
    master.refresh_from_db()
    assert mapping_summary(master) == ({"primary": {"own": own}} if own is not None else {})


@pytest.mark.django_db
def test_an_id_that_answers_at_the_oob_address_of_another_device_is_no_controller(client, servers):
    target = seed_mapping(make_device("edit-foreign-controller"), "primary", own=14005)
    _set_oob_ip(make_device("edit-foreign-controller-owner"))
    servers.primary.register_device_row(14006, 14006, ip="192.0.2.77")
    client.force_login(make_superuser("edit-foreign-controller-writer"))

    response = _submit(client, target, "primary", oob_id="14006", oob_type="idrac")

    assert _messages(response) == [REFUSALS[Reason.FOREIGN_CONTROLLER_ADDRESS]]
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14005}}


@pytest.mark.django_db
@pytest.mark.parametrize("answer", ["absent", "unreachable"])
def test_an_id_that_librenms_does_not_confirm_is_refused(client, servers, answer):
    target = make_device(f"edit-unconfirmed-{answer}")
    if answer == "unreachable":
        servers.primary.register_disconnect("/api/v0/devices/99001")
    client.force_login(make_superuser("edit-unconfirmed-writer"))

    response = _submit(client, target, "primary", own_id="99001")

    [text] = _messages(response)
    assert ("no device with the ID 99001" in text) is (answer == "absent")
    target.refresh_from_db()
    assert mapping_summary(target) == {}


@pytest.mark.django_db
def test_a_relink_keeps_an_oob_type_in_another_spelling(client, servers):
    """The unchanged type is no second change, so only the LibreNMS ID needs the confirmation."""
    stored = {"id": 14037, "oob": {"id": 14039, "type": "iLO"}}
    target = seed_malformed_entry(make_device("edit-oob-type-spelling"), "primary", stored)
    client.force_login(make_superuser("edit-oob-type-spelling-writer"))

    response = _apply_confirmation(client, _submit(client, target, "primary", own_id="14038"))

    assert response.status_code == 302, _messages(response)
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14038, "oob": 14039, "oob_type": "iLO"}}


@pytest.mark.django_db
def test_a_new_own_id_replaces_the_shown_one_and_keeps_the_other_servers(client, servers):
    target = make_device("edit-replace-own")
    seed_mapping(target, "secondary", own=14004, save=False)
    seed_mapping(target, "primary", own=14002, preferred=True)
    client.force_login(make_superuser("edit-replace-writer"))

    response = _apply_confirmation(client, _submit(client, target, "primary", own_id="14003"))

    assert response.status_code == 302
    target.refresh_from_db()
    assert mapping_summary(target) == {
        "secondary": {"own": 14004},
        "primary": {"own": 14003},
        "preferred": "primary",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("seed", "typed", "expected"),
    [
        ({"own": 14020}, {"oob_id": "14021", "oob_type": "idrac"}, {"own": 14020, "oob": 14021, "oob_type": "idrac"}),
        (None, {"oob_id": "14027", "oob_type": "oob"}, {"oob": 14027, "oob_type": "oob"}),
        ({"oob": 14033, "oob_type": "ilo"}, {"own_id": "14034"}, {"own": 14034, "oob": 14033, "oob_type": "ilo"}),
        (
            {"own": 14035, "oob": 14036, "oob_type": "ilo"},
            {"oob_type": "idrac"},
            {"own": 14035, "oob": 14036, "oob_type": "idrac"},
        ),
    ],
    ids=["add", "oob-only", "own-add", "type-only"],
)
def test_a_change_that_removes_no_host_id_writes_at_once(client, servers, seed, typed, expected):
    target = make_device(f"edit-oob-{next(_names)}")
    if seed is not None:
        seed_mapping(target, "primary", **seed)
    client.force_login(make_superuser("edit-oob-writer"))

    response = _submit(client, target, "primary", **typed)

    assert response.status_code == 302
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": expected}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("seed", "typed"),
    [
        ({"own": 14030}, {"own_id": "14030", "oob_id": "14030", "oob_type": "drac"}),
        ({"own": 14028, "oob": 14029, "oob_type": "ilo"}, {"own_id": "14029"}),
        (None, {"own_id": "14026", "oob_id": "14026", "oob_type": "idrac"}),
    ],
    ids=["oob-is-the-own-id", "own-is-the-oob-id", "both-new"],
)
def test_one_id_in_both_slots_is_refused_and_writes_nothing(client, servers, seed, typed):
    from netbox_librenms_plugin.server_mappings import ONE_ID_IN_BOTH_SLOTS

    target = make_device(f"edit-same-id-{next(_names)}")
    if seed is not None:
        seed_mapping(target, "primary", **seed)
    client.force_login(make_superuser("edit-same-id-writer"))
    records = _change_records(target)

    response = _submit(client, target, "primary", **typed)

    assert response.status_code == 302
    assert _messages(response) == [ONE_ID_IN_BOTH_SLOTS]
    assert _change_records(target) == records
    target.refresh_from_db()
    assert mapping_summary(target) == ({"primary": seed} if seed is not None else {})


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "action", "expected"),
    [
        ({"own_id": "14039"}, "relink", {"own": 14039, "oob": 14038, "oob_type": "ilo"}),
        ({"own_id": ""}, "relink", {"oob": 14038, "oob_type": "ilo"}),
        ({"oob_id": "14040", "oob_type": "ipmi"}, "change_oob", {"own": 14037, "oob": 14040, "oob_type": "ipmi"}),
        ({"oob_id": ""}, "change_oob", {"own": 14037}),
        ({"own_id": "", "oob_id": ""}, "unlink", None),
    ],
    ids=["own-replaced", "own-cleared", "oob-replaced", "oob-cleared", "both-cleared"],
)
def test_a_replacement_or_a_clear_renders_its_confirmation_and_writes_nothing(client, servers, typed, action, expected):
    from netbox_librenms_plugin.tests.view_test_helpers import domain_state

    target = seed_mapping(make_device(f"edit-confirm-{next(_names)}"), "primary", own=14037, oob=14038, oob_type="ilo")
    client.force_login(make_superuser("edit-confirm-writer"))
    before = domain_state()

    confirmation = _submit(client, target, "primary", **typed)

    assert confirmation.status_code == 200
    assert domain_state() == before
    assert confirmation.context["action"] == action
    _apply_confirmation(client, confirmation)
    target.refresh_from_db()
    assert mapping_summary(target) == ({"primary": expected} if expected else {})


@pytest.mark.django_db
def test_a_change_of_both_ids_at_once_is_refused(client, servers):
    target = seed_mapping(make_device("edit-both"), "primary", own=14041, oob=14042, oob_type="ilo")
    client.force_login(make_superuser("edit-both-writer"))

    response = _submit(client, target, "primary", own_id="14043", oob_id="14044")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14041, "oob": 14042, "oob_type": "ilo"}}


@pytest.mark.django_db
def test_a_new_own_id_with_a_new_oob_type_is_refused(client, servers):
    """A relink keeps the stored OOB controller, so the type change would be lost: each change is its own."""
    from netbox_librenms_plugin.tests.view_test_helpers import domain_state

    target = seed_mapping(make_device("edit-own-and-type"), "primary", own=14045, oob=14046, oob_type="ilo")
    client.force_login(make_superuser("edit-own-and-type-writer"))
    before = domain_state()

    response = _submit(client, target, "primary", own_id="14047", oob_type="idrac")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    assert domain_state() == before


@pytest.mark.django_db
def test_an_unchanged_form_writes_nothing(client, servers):
    target = seed_mapping(make_device("edit-unchanged"), "primary", own=14031, oob=14032, oob_type="ilo")
    client.force_login(make_superuser("edit-unchanged-writer"))
    records = _change_records(target)
    last_updated = type(target).objects.values_list("last_updated", flat=True).get(pk=target.pk)

    response = _submit(client, target, "primary")

    assert response.status_code == 302
    assert _change_records(target) == records
    assert type(target).objects.values_list("last_updated", flat=True).get(pk=target.pk) == last_updated
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14031, "oob": 14032, "oob_type": "ilo"}}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "own"),
    [({}, 14037), ({"own_id": "14038"}, 14038), ({"oob_type": "idrac"}, 14037)],
    ids=["unchanged", "relink", "retyped"],
)
@pytest.mark.parametrize("oob_type", ["ilo", "", "iLO"], ids=["typed", "blank-type", "type-not-offered"])
def test_a_save_keeps_an_oob_entry_without_an_id(client, servers, typed, own, oob_type):
    """The entry records an OOB type with no OOB ID; the reader counts it as an occupied OOB slot."""
    stored = {"id": 14037, "oob": {"type": oob_type}}
    target = seed_malformed_entry(make_device(f"edit-oob-type-only-{next(_names)}"), "primary", stored)
    client.force_login(make_superuser("edit-oob-type-only-writer"))

    response = _submit(client, target, "primary", **typed)
    if "own_id" in typed:
        response = _apply_confirmation(client, response)

    assert response.status_code == 302, _messages(response)
    target.refresh_from_db()
    expected = {"own": own, "oob_type": typed.get("oob_type", oob_type), "oob_recorded": True}
    assert mapping_summary(target) == {"primary": expected}


@pytest.mark.django_db
@pytest.mark.parametrize("shown_field", ["shown_own_id", "shown_oob_id"])
def test_a_malformed_shown_id_writes_nothing_on_an_empty_server(client, servers, shown_field):
    """An empty slot collapses to the same state as a shown value that is not an ID, so the post must refuse."""
    target = make_device(f"edit-malformed-{shown_field}")
    client.force_login(make_superuser(f"edit-malformed-{shown_field}-writer"))

    response = _post(client, target, **{shown_field: "abc", "own_id": "14001"})

    assert response.status_code == 302
    assert _messages(response) == [TRY_AGAIN_MESSAGE]
    target.refresh_from_db()
    assert mapping_summary(target) == {}


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["own_id", "oob_id"])
@pytest.mark.parametrize("owner_visible", [True, False], ids=["owner-visible", "owner-hidden"])
def test_an_id_that_another_object_owns_is_refused(client, servers, field, owner_visible):
    from dcim.models import Device

    target = seed_mapping(make_device(f"edit-conflict-target-{field}-{owner_visible}"), "primary", own=14040)
    owner = seed_mapping(make_device(f"edit-conflict-owner-{field}-{owner_visible}"), "primary", own=14041)
    if owner_visible:
        user = make_user_with_perms(
            f"edit-conflict-{field}-visible", [("change", Device)], constraints={"pk": target.pk}
        )
        user = grant(user, "view", Device)
    else:
        user = make_user_with_perms(
            f"edit-conflict-{field}-hidden", [("view", Device), ("change", Device)], constraints={"pk": target.pk}
        )
    client.force_login(user)
    typed = {"own_id": "14041"} if field == "own_id" else {"oob_id": "14041", "oob_type": "idrac"}

    response = _submit(client, target, "primary", **typed)

    assert response.status_code == 302
    [text] = _messages(response)
    assert "14041" in text
    assert (owner.name in text) is owner_visible
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14040}}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "typed",
    [
        {"own_id": "abc"},
        {"own_id": "0"},
        {"own_id": "-5"},
        {"own_id": "9223372036854775808"},
        {"oob_id": "1.5", "oob_type": "idrac"},
        {"oob_id": "14051", "oob_type": "toaster"},
        {"oob_id": "14051", "oob_type": ""},
    ],
    ids=["text", "zero", "negative", "above-bigint", "oob-fraction", "unknown-type", "no-type"],
)
def test_a_bad_value_is_refused(client, servers, typed):
    target = seed_mapping(make_device(f"edit-bad-{next(_names)}"), "primary", own=14050)
    client.force_login(make_superuser("edit-bad-writer"))
    records = _change_records(target)

    response = _submit(client, target, "primary", **typed)

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    assert _change_records(target) == records
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14050}}


@pytest.mark.django_db
@pytest.mark.parametrize("server_key", ["retired", "", "_preferred_server"])
def test_a_server_that_is_not_configured_is_refused(client, servers, server_key):
    target = seed_mapping(make_device(f"edit-unknown-server-{server_key}"), "retired", own=14060)
    client.force_login(make_superuser("edit-unknown-server-writer"))

    response = _post(client, target, server_key=server_key, own_id="14061")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    target.refresh_from_db()
    assert mapping_summary(target) == {"retired": {"own": 14060}}


@pytest.mark.django_db
def test_an_invalid_stored_mapping_is_refused_and_offers_no_form(client, servers):
    target = seed_quarantined(make_device("edit-quarantined"))
    client.force_login(make_superuser("edit-quarantined-writer"))

    assert _editor_forms(client, target) == {}
    response = _post(client, target, own_id="14070")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    target.refresh_from_db()
    assert mapping_summary(target) == {"quarantined": True}


@pytest.mark.django_db
def test_a_legacy_stored_mapping_is_refused(client, servers):
    from netbox_librenms_plugin.server_mappings import ContainerStatus, read_mapping

    target = seed_stored_mapping(make_device("edit-legacy"), 14071, save=True)
    client.force_login(make_superuser("edit-legacy-writer"))

    response = _post(client, target, own_id="14072")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    target.refresh_from_db()
    mapping = read_mapping(target)
    assert (mapping.container, mapping.legacy.readable_id) == (ContainerStatus.LEGACY, 14071)


@pytest.mark.django_db
def test_a_merged_server_entry_is_refused(client, servers):
    winner = make_device("edit-merge-winner")
    target = seed_mapping(make_device("edit-merge-donor"), "primary", migrated_to=winner.pk)
    client.force_login(make_superuser("edit-merge-writer"))

    response = _post(client, target, own_id="14073")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"migrated_to": winner.pk}}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entry",
    [
        {"id": "bad", "oob": {"id": 14074, "type": "idrac"}},
        {"id": 14075, "note": "hand edit"},
        {"id": 14076, "oob": "garbage"},
        {"id": 14079, "_migrated_to": "garbage"},
        {"oob": {"id": 14080, "type": "ilo"}, "_migrated_to": 5},
    ],
    ids=["malformed-own-id", "unknown-key", "malformed-oob", "marker-beside-own-id", "marker-beside-oob-id"],
)
def test_a_malformed_server_entry_is_refused_and_kept(client, servers, entry):
    """The form cannot show every stored part of a malformed entry, so a save would drop the part it hides."""
    target = seed_stored_mapping(make_device(f"edit-malformed-{next(_names)}"), {"primary": entry}, save=True)
    client.force_login(make_superuser("edit-malformed-writer"))
    records = _change_records(target)

    response = _submit(client, target, "primary")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    assert _change_records(target) == records
    target.refresh_from_db()
    assert stored_mapping_for_test(target) == {"primary": entry}


@pytest.mark.django_db
def test_a_second_mapping_keeps_the_sole_mapping_as_the_preferred_server(client, servers):
    """The installation default is primary, so without a preference the page would leave secondary."""
    target = seed_mapping(make_device("edit-second-mapping"), "secondary", own=14077)
    client.force_login(make_superuser("edit-second-mapping-writer"))

    action, fields = _editor_forms(client, target, server_key="secondary")["primary"]

    response = client.post(action, {**fields, "own_id": "14078"})

    assert response.status_code == 302
    target.refresh_from_db()
    assert mapping_summary(target) == {
        "secondary": {"own": 14077},
        "primary": {"own": 14078},
        "preferred": "secondary",
    }


@pytest.mark.django_db
def test_an_object_outside_the_change_scope_is_not_found(client, servers):
    from dcim.models import Device

    target = make_device("edit-outside-scope")
    allowed = make_device("edit-inside-scope")
    user = make_user_with_perms("edit-scoped-writer", [("change", Device)], constraints={"pk": allowed.pk})
    client.force_login(user)

    response = _post(client, target, own_id="14080")

    assert response.status_code == 404
    target.refresh_from_db()
    assert mapping_summary(target) == {}


@pytest.mark.django_db
def test_an_edit_that_moves_the_object_out_of_the_change_scope_is_rolled_back(client, servers, flushed_events):
    """A change constraint can read the mapping, so an edit that leaves the scope writes nothing."""
    from dcim.models import Device

    from netbox_librenms_plugin.transactions import outside_change_scope

    target = seed_mapping(make_device("edit-scope-exit"), "primary", own=14600)
    no_oob = {"custom_field_data__librenms_id__primary__oob__isnull": True}  # nosemgrep: no-stored-mapping-access-orm
    user = make_user_with_perms("edit-scope-exit-writer", [("view", Device), ("change", Device)], constraints=no_oob)
    client.force_login(user)
    records = _change_records(target)

    response = _submit(client, target, "primary", oob_id="14601", oob_type="idrac")

    assert response.status_code == 302
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14600}}
    assert _change_records(target) == records
    assert ("device", target.pk) not in flushed_events
    assert _messages(response) == [str(outside_change_scope(target))]


@pytest.mark.django_db
def test_a_viewer_without_change_permission_gets_no_form(client, servers):
    from dcim.models import Device

    target = seed_mapping(make_device("edit-view-only"), "primary", own=14081)
    _register_device(servers.primary, 14081, target.name)
    client.force_login(make_user_with_perms("edit-view-only-reader", [("view", Device)]))

    assert _editor_forms(client, target) == {}


@pytest.mark.django_db
def test_an_unmapped_page_with_a_server_key_offers_the_form(client, servers):
    """An object without a mapping opens on the requested server, and the page lets the user create the mapping."""
    target = make_device("edit-unmapped-server-key")
    client.force_login(make_superuser("edit-unmapped-server-key-writer"))

    action, fields = _editor_forms(client, target, server_key="primary")["primary"]
    response = client.post(action, {**fields, "own_id": "14083"})

    assert response.status_code == 302
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14083}}


@pytest.mark.django_db
@pytest.mark.parametrize("make", [make_device, make_vm], ids=["device", "virtualmachine"])
def test_a_legacy_page_with_another_server_key_is_blocked(client, servers, make):
    """A legacy ID opens only on the installation default, so another server's device never gets a Convert ID."""
    from netbox_librenms_plugin.server_selection import ServerSelectionState
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_legacy

    target = seed_legacy(make(f"edit-legacy-secondary-{make.__name__}"), 14095)
    _register_device(servers.secondary, 14095, "unrelated-secondary-device")
    client.force_login(make_superuser(f"edit-legacy-secondary-{make.__name__}-writer"))

    response = client.get(_sync_url(target), {"server_key": "secondary"})

    assert response.status_code == 200
    assert response.context["server_selection_state"] == ServerSelectionState.INVALID
    convert_url = reverse("plugins:netbox_librenms_plugin:convert_legacy_librenms_id", kwargs={"pk": target.pk})
    assert convert_url not in response.content.decode()
    assert servers.secondary.requests == []


@pytest.mark.django_db
def test_the_form_is_offered_only_for_the_configured_servers(client, servers):
    target = seed_mapping(make_device("edit-server-list"), "retired", own=14082)
    client.force_login(make_superuser("edit-server-list-writer"))

    assert set(_editor_forms(client, target)) == {"primary", "secondary"}


def _register_device(server, device_id, name):
    server.register(
        f"/api/v0/devices/{device_id}",
        {"status": "ok", "devices": [{"device_id": device_id, "sysName": name, "hostname": name}]},
    )


@transactional_db_with_all_apps()
def test_a_change_between_the_render_and_the_lock_is_a_conflict(client, servers):
    from django.db import connection

    from netbox_librenms_plugin.tests.lock_conflict_helpers import second_connection

    target = seed_mapping(make_device("edit-concurrent"), "primary", own=14090)
    _register_device(servers.primary, 14090, target.name)
    client.force_login(make_superuser("edit-concurrent-writer"))
    action, fields = _editor_forms(client, target)["primary"]
    other_writer = seed_mapping(type(target)(), "primary", own=14091, save=False)
    # An OOB add on an empty OOB writes at once, so the editor locks the row.

    with second_connection() as other:
        committed = []

        def commit_before_the_lock(execute, sql, params, many, context):
            if not committed and 'FROM "dcim_device"' in sql and "FOR UPDATE" in sql.upper():
                seed_mapping_row(target, other_writer, connection=other)
                other.commit()
                committed.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(commit_before_the_lock):
            response = client.post(action, {**fields, "oob_id": "14092", "oob_type": "idrac"})

    assert committed
    assert response.status_code == 302
    assert _messages(response) == [TRY_AGAIN_MESSAGE]
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14091}}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "expected"),
    [({"oob_id": ""}, {"own": 14300}), ({"own_id": "14302"}, {"own": 14302, "oob": 14301, "oob_type": "idrac"})],
    ids=["oob-cleared", "own-replaced"],
)
def test_an_edit_survives_the_page_load_after_the_redirect(client, servers, typed, expected):
    """Matching finds the device by name as 14300; the page load after the save must not write that ID back."""
    target = seed_mapping(
        make_device(f"edit-discoverable-{next(_names)}"), "primary", own=14300, oob=14301, oob_type="idrac"
    )
    for device_id in (14300, 14302):
        _register_device(servers.primary, device_id, target.name)
    servers.primary.register(
        f"/api/v0/devices/{target.name}",
        {"status": "ok", "devices": [{"device_id": 14300, "sysName": target.name, "hostname": target.name}]},
    )
    client.force_login(make_superuser("edit-discoverable-writer"))

    response = _apply_confirmation(client, _submit(client, target, "primary", **typed))
    assert response.status_code == 302
    assert client.get(response.url).status_code == 200

    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": expected}


@pytest.mark.django_db
def test_the_editor_of_a_member_page_edits_the_mapping_of_the_master(client, servers):
    """The master holds every server of the chassis, so the member page edits the master's mapping."""
    _chassis, (first, second) = make_virtual_chassis_members("edit-vc")
    seed_mapping(first, "primary", own=14200, save=False)
    seed_mapping(first, "secondary", oob=14201, oob_type="ilo", save=False)
    seed_mapping(first, "secondary", own=14202)
    client.force_login(make_superuser("edit-vc-writer"))

    response = client.get(_sync_url(second), {"server_key": "secondary"})
    assert response.status_code == 200
    parser = _EditorForms()
    parser.feed(response.content.decode())
    forms = {form["fields"]["server_key"]: form for form in parser.forms.values()}
    action, fields = forms["primary"]["action"], forms["primary"]["fields"]
    assert action == reverse("plugins:netbox_librenms_plugin:edit_server_mapping", args=[first.pk])

    response = _apply_confirmation(client, client.post(action, {**fields, "own_id": "14203"}))

    assert response.status_code == 302
    first.refresh_from_db()
    second.refresh_from_db()
    assert mapping_summary(first) == {
        "primary": {"own": 14203},
        "secondary": {"own": 14202, "oob": 14201, "oob_type": "ilo"},
    }
    assert mapping_summary(second) == {}


@pytest.mark.django_db
@pytest.mark.parametrize("viewed", [0, 1], ids=["master", "member"])
def test_a_chassis_split_across_members_shows_no_editor_on_any_member_page(client, servers, viewed):
    """A member that is not the master holds a mapping, so no member page edits until the data moves to the master."""
    _chassis, members = make_virtual_chassis_members(f"edit-each-owner-{viewed}")
    seed_mapping(members[0], "primary", own=14300)
    seed_mapping(members[1], "secondary", own=14301)
    client.force_login(make_superuser(f"edit-each-owner-writer-{viewed}"))

    response = client.get(_sync_url(members[viewed]), {"server_key": "secondary"})

    assert response.status_code == 200
    assert response.context["chassis_owner_problem"]["problem"] == "misplaced"
    parser = _EditorForms()
    parser.feed(response.content.decode())
    assert not parser.forms


@pytest.mark.django_db
def test_a_vc_member_page_proposes_the_match_and_an_editor_save_stores_only_the_typed_values(client, servers):
    """The page shows the LibreNMS device that matches the member by name; only Link would store its ID."""
    _chassis, (first, _second) = make_virtual_chassis_members("edit-vc-discovery")
    seed_mapping(first, "primary", own=14400)
    _register_device(servers.secondary, 14402, first.name)
    servers.secondary.register(
        f"/api/v0/devices/{first.name}",
        {"status": "ok", "devices": [{"device_id": 14402, "hostname": first.name, "ip": "198.18.90.1"}]},
    )
    client.force_login(make_superuser("edit-vc-discovery-writer"))
    created = _submit(client, first, "secondary", oob_id="14401", oob_type="idrac")
    rendered = client.get(created.url)
    assert rendered.status_code == 200
    assert rendered.context["link"]["librenms_id"] == 14402
    parser = _EditorForms()
    parser.feed(rendered.content.decode())
    form = next(form for form in parser.forms.values() if form["fields"]["server_key"] == "secondary")

    response = _apply_confirmation(
        client, client.post(form["action"], {**form["fields"], "oob_id": "14403", "oob_type": "ilo"})
    )

    assert response.status_code == 302
    first.refresh_from_db()
    assert mapping_summary(first) == {
        "primary": {"own": 14400},
        "secondary": {"oob": 14403, "oob_type": "ilo"},
        "preferred": "primary",
    }


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["device", "chassis", "vm"])
@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ({"own_id": "14510"}, {"own": 14510, "oob": 14501, "oob_type": "idrac"}),
        ({"oob_id": "14511", "oob_type": "ilo"}, {"own": 14500, "oob": 14511, "oob_type": "ilo"}),
        ({"oob_id": "", "oob_type": ""}, {"own": 14500}),
    ],
    ids=["own-replace", "oob-replace", "oob-clear"],
)
def test_a_confirmed_host_change_clears_only_its_servers_ports(client, servers, kind, typed, expected):
    """The editor confirms the host and port changes before it writes any row of the scope."""
    from virtualization.models import VirtualMachine, VMInterface

    from netbox_librenms_plugin.confirmation_intent import FIELD
    from netbox_librenms_plugin.tests.view_test_helpers import domain_state

    tag = f"edit-cascade-{kind}-{next(_names)}"
    if kind == "chassis":
        _chassis, parents = make_virtual_chassis_members(tag)
        target = parents[0]
    else:
        target = make_vm(tag) if kind == "vm" else make_device(tag)
        parents = [target]
    seed_mapping(target, "primary", own=14500, oob=14501, oob_type="idrac", save=False)
    seed_mapping(target, "secondary", own=14502, preferred=True)
    interfaces = []
    for index, parent in enumerate(parents):
        if isinstance(parent, VirtualMachine):
            interface = VMInterface.objects.create(virtual_machine=parent, name=f"eth{index}")
        else:
            interface = make_interface(parent, f"eth{index}")
        seed_mapping(interface, "primary", own=15500 + index, save=False)
        seed_mapping(interface, "secondary", own=15600 + index)
        interfaces.append(interface)
    outside = seed_mapping(make_interface(make_device(f"{tag}-outside"), "eth0"), "primary", own=15700)
    client.force_login(make_superuser(f"{tag}-writer"))
    before = domain_state()
    records = {interface.pk: _change_records(interface) for interface in interfaces}

    action, fields = _editor_forms(client, target, server_key="secondary")["primary"]
    confirmation = client.post(action, {**fields, **typed})

    assert confirmation.status_code == 200
    assert domain_state() == before
    assert {row["name"] for row in confirmation.context["interfaces"]} == {row.name for row in interfaces}
    context = confirmation.context
    response = client.post(context["action_url"], {"server_key": "primary", FIELD: [context["token"]]})

    assert response.status_code == 302
    target.refresh_from_db()
    assert mapping_summary(target) == {
        "primary": expected,
        "secondary": {"own": 14502},
        "preferred": "secondary",
    }
    for index, interface in enumerate(interfaces):
        interface.refresh_from_db()
        assert mapping_summary(interface) == {"secondary": {"own": 15600 + index}}
        assert _change_records(interface) == records[interface.pk] + 1
    outside.refresh_from_db()
    assert mapping_summary(outside) == {"primary": {"own": 15700}}


@pytest.mark.django_db
def test_a_change_of_both_ids_at_once_is_refused(client, servers):
    target = seed_mapping(make_device("edit-both"), "primary", own=14041, oob=14042, oob_type="ilo")
    client.force_login(make_superuser("edit-both-writer"))

    response = _submit(client, target, "primary", own_id="14043", oob_id="14044")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14041, "oob": 14042, "oob_type": "ilo"}}


@pytest.mark.django_db
def test_a_new_own_id_with_a_new_oob_type_is_refused(client, servers):
    """A relink keeps the stored OOB controller, so the type change would be lost: each change is its own."""
    from netbox_librenms_plugin.tests.view_test_helpers import domain_state

    target = seed_mapping(make_device("edit-own-and-type"), "primary", own=14045, oob=14046, oob_type="ilo")
    client.force_login(make_superuser("edit-own-and-type-writer"))
    before = domain_state()

    response = _submit(client, target, "primary", own_id="14047", oob_type="idrac")

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    assert domain_state() == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("typed", "action", "expected"),
    [
        ({"own_id": "14039"}, "relink", {"own": 14039, "oob": 14038, "oob_type": "ilo"}),
        ({"oob_id": "14040", "oob_type": "ipmi"}, "change_oob", {"own": 14037, "oob": 14040, "oob_type": "ipmi"}),
        ({"oob_id": ""}, "change_oob", {"own": 14037}),
    ],
    ids=["own-replaced", "oob-replaced", "oob-cleared"],
)
def test_a_replacement_or_a_clear_renders_its_confirmation_and_writes_nothing(client, servers, typed, action, expected):
    from netbox_librenms_plugin.tests.view_test_helpers import domain_state

    target = seed_mapping(make_device(f"edit-confirm-{next(_names)}"), "primary", own=14037, oob=14038, oob_type="ilo")
    client.force_login(make_superuser("edit-confirm-writer"))
    before = domain_state()

    confirmation = _submit(client, target, "primary", **typed)

    assert confirmation.status_code == 200
    assert domain_state() == before
    assert confirmation.context["action"] == action
    _apply_confirmation(client, confirmation)
    target.refresh_from_db()
    assert mapping_summary(target) == ({"primary": expected} if expected else {})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "typed", [{"oob_id": ""}, {"oob_id": "14040", "oob_type": "ipmi"}], ids=["oob-cleared", "oob-replaced"]
)
def test_an_oob_change_does_not_make_a_controller_id_the_host_id(client, servers, typed):
    """Older code stored the controller ID in both slots; without its OOB slot that ID would read as the host."""
    from netbox_librenms_plugin.tests.mapping_fixtures import seed_malformed_entry

    target = make_device(f"edit-both-slots-{next(_names)}")
    seed_malformed_entry(target, "primary", {"id": 14051, "oob": {"id": 14051, "type": "ilo"}})
    client.force_login(make_superuser(f"edit-both-slots-writer-{next(_names)}"))

    refused = _submit(client, target, "primary", **typed)

    assert refused.status_code == 302
    (refusal,) = _messages(refused)
    assert "Replace the LibreNMS ID first" in refusal
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14051, "oob": 14051, "oob_type": "ilo"}}
    # The host ID comes first, and then the entry is an ordinary one.
    _apply_confirmation(client, _submit(client, target, "primary", own_id="14052"))
    target.refresh_from_db()
    assert mapping_summary(target) == {"primary": {"own": 14052, "oob": 14051, "oob_type": "ilo"}}


@pytest.mark.django_db
@pytest.mark.parametrize("typed", [{"own_id": "14062"}, {"own_id": "", "oob_id": ""}], ids=["replaced", "cleared"])
@pytest.mark.parametrize("model", ["device", "virtualmachine"])
def test_an_edit_of_custom_fields_that_became_unreadable_is_refused(client, servers, model, typed):
    from netbox_librenms_plugin.tests.view_test_helpers import domain_state

    name = f"edit-unreadable-{next(_names)}"
    target = make_device(name) if model == "device" else make_vm(name)
    seed_mapping(target, "primary", own=14061)
    client.force_login(make_superuser(f"{name}-writer"))
    action, fields = _editor_forms(client, target)["primary"]
    type(target).objects.filter(pk=target.pk).update(custom_field_data=[])
    before = domain_state()

    response = client.post(action, {**fields, **typed})

    assert response.status_code == 302
    assert len(_messages(response)) == 1
    assert domain_state() == before
