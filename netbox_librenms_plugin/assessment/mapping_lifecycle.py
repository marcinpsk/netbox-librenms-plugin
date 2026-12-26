"""
Assess the mapping lifecycle operations of a NetBox device or VM on one server, and offer them.

Link stores the LibreNMS device that the object matches. Unlink, relink and change_oob remove or
replace a host ID, and clear that server's port IDs on the interfaces of the object's scope.
"""

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from enum import StrEnum

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin.identity_rule import REFUSALS, Reason, RowFacts, Slots, named_verdict
from netbox_librenms_plugin.import_utils.disclosure import visible_pks
from netbox_librenms_plugin.mapping_owner import mapping_ownership
from netbox_librenms_plugin.matching import (
    CANDIDATE_PAIRS,
    Candidate,
    Conflict,
    Match,
    NoMatch,
    NotChecked,
    Unreachable,
    find_librenms_match,
)
from netbox_librenms_plugin.server_mappings import (
    AmbiguousLibreNMSIdError,
    ContainerStatus,
    MalformedCustomFieldData,
    MappingRole,
    ServerState,
    chassis_links,
    device_identity_owner,
    host_change_scope,
    host_entry,
    identity_owners,
    is_writable,
    read_mapping,
    release_server,
    stored_entry_digest,
)

# The stored forms on which a link can write an own ID; matching proposes nothing on any other.
_LINKABLE = frozenset({ContainerStatus.ABSENT, ContainerStatus.SCOPED})


class LinkState(StrEnum):
    """What the assessment found for one object on one server."""

    LINKED = "linked"
    REFUSED = "refused"
    # The entry records a merge marker: the links of the object went to the winner.
    MERGED = "merged"
    MATCH = "match"
    OWNED = "owned"
    # The identity rule refuses the match as the host of the object, for example because it is a controller.
    NOT_HOST = "not_host"
    # The two probes of one candidate pair found two different devices.
    CONFLICT = "conflict"
    NO_MATCH = "no_match"
    UNREACHABLE = "unreachable"
    NOT_CHECKED = "not_checked"


@dataclass(frozen=True)
class LinkIdentity:
    """The object, and the server whose own ID the link sets."""

    model: str
    pk: int
    server: str


@dataclass(frozen=True)
class LinkFacts:
    """What LibreNMS told about the device of a new link: the writer decides the identity from these facts again."""

    # A token field holds no list, and no address or name holds a line break.
    addresses: str
    names: str
    os: str
    hardware: str

    @classmethod
    def of(cls, facts):
        """Return the token form of the :class:`RowFacts` *facts*."""
        return cls("\n".join(sorted(facts.addresses)), "\n".join(facts.names), facts.os, facts.hardware)

    def row_facts(self, librenms_id):
        """Return the :class:`RowFacts` of the LibreNMS device *librenms_id*."""
        return RowFacts(
            device_id=librenms_id,
            addresses=frozenset(self.addresses.split("\n")) - {""},
            names=tuple(name for name in self.names.split("\n") if name),
            os=self.os,
            hardware=self.hardware,
        )


@dataclass(frozen=True)
class LinkChoices:
    """The LibreNMS device that the operator confirms, the lookup candidate that matched it, and what the lookup read."""

    librenms_id: int
    matched_by: str
    facts: LinkFacts
    # JSON of the facts of each other device that the lookup found and refused, by LibreNMS ID.
    refused: str

    @classmethod
    def of(cls, match):
        """Return the choices that confirm *match*."""
        refused = {other.librenms_id: asdict(LinkFacts.of(other.facts)) for other in match.refused}
        return cls(match.librenms_id, match.candidate.value, LinkFacts.of(match.facts), json.dumps(refused))

    def refused_facts(self):
        """Return the :class:`RowFacts` of each refused device."""
        return [
            LinkFacts(**facts).row_facts(int(librenms_id)) for librenms_id, facts in json.loads(self.refused).items()
        ]


@dataclass(frozen=True)
class LinkPrimaryIP:
    """A primary IP address that a probe sent."""

    pk: int
    address: str


@dataclass(frozen=True)
class LinkInputs:
    """Both primary IPs, which every lookup asks for, and the later inputs up to and including the matched one."""

    primary_ip4: LinkPrimaryIP | None
    primary_ip6: LinkPrimaryIP | None
    dns_name4: str | None
    dns_name6: str | None
    name: str | None


@dataclass(frozen=True)
class LinkChassis:
    """The virtual chassis of a Device, and whether the Device is its mapping owner: the master."""

    pk: int
    owner: bool


@dataclass(frozen=True)
class LinkAssumptions:
    """The stored mapping that the link writes over, the refusal of the identity rule, the chassis, and the match."""

    linkable: bool
    own_id: int | None
    migrated: bool
    # The first reason of the identity rule, None when it accepts the match as the host of the object.
    refusal: str | None
    # Why the rule refuses each other device that the lookup found: another reason can change the match.
    refused: str
    chassis: LinkChassis | None
    inputs: LinkInputs
    # The URL of the LibreNMS instance that matched: the same server key can name another instance later.
    instance: str


@dataclass(frozen=True)
class LinkEffects:
    """The own LibreNMS ID that the link stores on the server."""

    own_id: int


@intent.register
@dataclass(frozen=True)
class Link:
    """Store the matched LibreNMS ID as the own ID of the object on the server."""

    RESOURCE = intent.Resource.MAPPING_LIFECYCLE
    ACTION = "link"

    identity: LinkIdentity
    choices: LinkChoices
    assumptions: LinkAssumptions
    effects: LinkEffects

    def claims(self):
        """Take the own-ID slot of the object on the server, and the LibreNMS ID in the device space."""
        identity = self.identity
        return (
            intent.Claim(f"mapping.own:{identity.model}:{identity.pk}:{identity.server}", True),
            intent.Claim(f"mapping.identity:{identity.server}:device:{self.effects.own_id}", True),
        )


def bound_inputs(inputs, matched_by):
    """Return the lookup inputs that a match by *matched_by* read: both primary IPs, and every later input to its pair."""
    order = list(Candidate)
    reached = max(order.index(candidate) for candidate in CANDIDATE_PAIRS[Candidate(matched_by)])

    def read(candidate, value):
        return value if reached >= order.index(candidate) else None

    ip4, ip6 = inputs.primary_ip4, inputs.primary_ip6
    return LinkInputs(
        primary_ip4=LinkPrimaryIP(ip4.pk, ip4.address) if ip4 is not None else None,
        primary_ip6=LinkPrimaryIP(ip6.pk, ip6.address) if ip6 is not None else None,
        dns_name4=read(Candidate.DNS_NAME4, ip4.dns_name if ip4 is not None else None),
        dns_name6=read(Candidate.DNS_NAME6, ip6.dns_name if ip6 is not None else None),
        name=read(Candidate.NAME, inputs.name),
    )


def _chassis(obj):
    """Return the chassis of *obj* and whether *obj* is its mapping owner; None outside a chassis."""
    chassis_id = getattr(obj, "virtual_chassis_id", None)
    if chassis_id is None:
        return None
    owner = mapping_ownership(obj).owner
    return LinkChassis(chassis_id, owner is not None and owner.pk == obj.pk)


def _refused_reasons(verdicts):
    """Return the reasons of each refused device, by LibreNMS ID, as one text."""
    return "; ".join(f"{verdict.device_id}: {', '.join(sorted(verdict.reasons))}" for verdict in verdicts)


def build_link(obj, server, *, choices, inputs, verdict, refused):
    """
    Return the link operation of *obj* for the confirmed *choices*, from the state that the caller read.

    The assessment and the rebuild both call this, so an operation compares equal only when the
    stored mapping, the identity verdict, the chassis owner and the lookup inputs are the same.

    Args:
        obj (Device | VirtualMachine): The object, as the caller read it.
        server (LibreNMSAPI): A client bound to the server.
        choices (LinkChoices): The matched LibreNMS ID, its candidate and its facts.
        inputs (LookupInputs): The lookup inputs of *obj*.
        verdict (Verdict): The decision of the identity rule on the ID as the host of *obj*.
        refused (Iterable[Verdict]): The decision on each other device of the *choices*, in their order.

    """
    server_key = server.server_key
    mapping = read_mapping(obj)
    return Link(
        identity=LinkIdentity(obj._meta.label_lower, obj.pk, server_key),
        choices=choices,
        assumptions=LinkAssumptions(
            linkable=_linkable(mapping, server_key),
            own_id=mapping.own_id(server_key),
            migrated=_merged(mapping, server_key),
            refusal=verdict.reason.value if verdict.reason is not None else None,
            refused=_refused_reasons(refused),
            chassis=_chassis(obj),
            inputs=bound_inputs(inputs, choices.matched_by),
            instance=server.librenms_url,
        ),
        effects=LinkEffects(choices.librenms_id),
    )


@dataclass(frozen=True)
class LinkAssessment:
    """The link state of one object on one server, the match, the owner of a matched ID, the refusal, and the offer."""

    state: LinkState
    server_key: str
    match: Match | None = None
    owner: object = None
    offer: intent.Offer | None = None
    conflict_ids: tuple = ()
    refusal: str | None = None


_UNMATCHED_STATES = {NoMatch: LinkState.NO_MATCH, Unreachable: LinkState.UNREACHABLE, NotChecked: LinkState.NOT_CHECKED}


def _linkable(mapping, server_key):
    """Return whether a link can store an own ID: a usable mapping, and no unreadable entry on the server."""
    return mapping.container in _LINKABLE and is_writable(mapping, server_key)


def _merged(mapping, server_key):
    """Return whether the entry on the server records a migration marker; a marker beside an OOB ID counts too."""
    entry = mapping.server(server_key)
    return entry is not None and entry.migration.recorded


def link_state_without_matching(obj, server_key):
    """Return LINKED, REFUSED or MERGED when the stored mapping decides the state, else None; this sends no request."""
    try:
        mapping = read_mapping(obj)
    except MalformedCustomFieldData:
        # Custom fields that are not an object hold no mapping, so the row asks for repair.
        return LinkState.REFUSED
    own_id = mapping.own_id(server_key)
    linkable = _linkable(mapping, server_key)
    if (own_id is not None or linkable) and _merged(mapping, server_key):
        return LinkState.MERGED
    if mapping.host_id(server_key) is not None:
        return LinkState.LINKED
    return None if linkable and own_id is None else LinkState.REFUSED


def read_link_assessment(obj, server, context, *, deadline=None):
    """
    Match *obj* on the server of the client *server* and offer the link of a match that the identity rule accepts.

    It writes nothing. An object with an own ID, or whose stored value or merge marker refuses a link,
    gets no match, and neither does a member of a chassis that a merge retired.

    Args:
        obj (Device | VirtualMachine): The object.
        server (LibreNMSAPI): A client bound to the server.
        context (IntentContext | None): The context of the offer; None offers nothing.
        deadline (matching.Deadline | None): The deadline of the lookup.

    Returns:
        LinkAssessment: The state, and for a match its offer.

    """
    server_key = server.server_key
    if (state := link_state_without_matching(obj, server_key)) is not None:
        return LinkAssessment(state, server_key)
    if chassis_links(obj, server_key).is_merged:
        return LinkAssessment(LinkState.MERGED, server_key)
    result = find_librenms_match(obj, server, deadline=deadline)
    if isinstance(result, Conflict):
        return LinkAssessment(LinkState.CONFLICT, server_key, conflict_ids=result.librenms_ids)
    if not isinstance(result, Match):
        return LinkAssessment(_UNMATCHED_STATES[type(result)], server_key)
    if result.verdict.reason is Reason.IDENTITY_OWNED:
        owners = identity_owners(server_key, result.librenms_id, exclude=[(type(obj), obj.pk)])
        # Several objects can hold the ID already; none of them is named.
        owner = owners[0] if len(owners) == 1 else None
        return LinkAssessment(LinkState.OWNED, server_key, match=result, owner=owner)
    if not result.verdict.allowed:
        return LinkAssessment(LinkState.NOT_HOST, server_key, match=result, refusal=result.verdict.refusal)
    operation = build_link(
        obj,
        server,
        choices=LinkChoices.of(result),
        inputs=result.inputs,
        verdict=result.verdict,
        refused=[other.verdict for other in result.refused],
    )
    return LinkAssessment(
        LinkState.MATCH,
        server_key,
        match=result,
        offer=intent.offer(operation, context) if context is not None else None,
    )


# Host changes: unlink, relink and change_oob.


@dataclass(frozen=True)
class HostChangeIdentity:
    """The object, and the server whose entry the change replaces."""

    model: str
    pk: int
    server: str


@dataclass(frozen=True)
class HostEntryBinding:
    """The own ID and the OOB controller that the object holds on the server before the change, and its stored digest."""

    own_id: int | None
    oob_id: int | None
    oob_type: str | None
    digest: str


@dataclass(frozen=True)
class SetBinding:
    """A set of rows, bound by its size and the SHA-256 digest of its canonical sorted list."""

    count: int
    digest: str


@dataclass(frozen=True)
class HostChangeAssumptions:
    """The stored entry that the change replaces, the chassis membership, and the refused interface values."""

    scoped: bool
    migrated: bool
    entry: HostEntryBinding
    membership: SetBinding
    refused_interfaces: int


@dataclass(frozen=True)
class ClaimingHostChangeAssumptions(HostChangeAssumptions):
    """The assumptions of a change that can store a new ID, and why the identity rule refuses that ID, or None."""

    refusal: str | None


@dataclass(frozen=True)
class UnlinkChoices:
    """Unlink has no operator choice: it removes the whole entry."""


@dataclass(frozen=True)
class UnlinkEffects:
    """The interface entries that the unlink clears, and whether it removes the preference for the server."""

    interfaces: SetBinding
    clears_preference: bool


@dataclass(frozen=True)
class RelinkChoices:
    """The own ID that replaces the stored one, with the facts of its LibreNMS device; None clears it."""

    own_id: int | None
    facts: LinkFacts | None


@dataclass(frozen=True)
class RelinkEffects:
    """The own ID that the relink stores, and the interface entries that it clears."""

    own_id: int | None
    interfaces: SetBinding


@dataclass(frozen=True)
class ChangeOOBChoices:
    """The OOB controller ID and type that replace the stored ones, with its facts; a None ID clears them."""

    oob_id: int | None
    oob_type: str | None
    facts: LinkFacts | None


@dataclass(frozen=True)
class ChangeOOBEffects:
    """The OOB controller that the change stores, and the interface entries that it clears."""

    oob_id: int | None
    oob_type: str | None
    interfaces: SetBinding


def _entry_claim(identity):
    return intent.Claim(f"mapping.entry:{identity.model}:{identity.pk}:{identity.server}", True)


def _identity_claim(identity, librenms_id):
    return intent.Claim(f"mapping.identity:{identity.server}:device:{librenms_id}", True)


@intent.register
@dataclass(frozen=True)
class Unlink:
    """Remove the whole entry of the object on the server, and clear the server's port IDs in its scope."""

    RESOURCE = intent.Resource.MAPPING_LIFECYCLE
    ACTION = "unlink"

    identity: HostChangeIdentity
    choices: UnlinkChoices
    assumptions: HostChangeAssumptions
    effects: UnlinkEffects

    def claims(self):
        """Take the entry of the object on the server."""
        return (_entry_claim(self.identity),)

    @staticmethod
    def target(entry, choices):
        """Return the entry after the change: none."""
        return None

    @staticmethod
    def claimed_id(choices):
        """Return the ID that the change stores: none."""
        return None


@intent.register
@dataclass(frozen=True)
class Relink:
    """Replace or clear the own ID of the object on the server, and clear the server's port IDs in its scope."""

    RESOURCE = intent.Resource.MAPPING_LIFECYCLE
    ACTION = "relink"
    ROLE = MappingRole.OWN

    identity: HostChangeIdentity
    choices: RelinkChoices
    assumptions: ClaimingHostChangeAssumptions
    effects: RelinkEffects

    def claims(self):
        """Take the entry of the object on the server, and the new own ID in the device space."""
        own_id = self.effects.own_id
        return (_entry_claim(self.identity), *((_identity_claim(self.identity, own_id),) if own_id else ()))

    @staticmethod
    def target(entry, choices):
        """Return the entry after the change: the new own ID, and the OOB controller as it is."""
        return ServerState(entry.server, own_id=choices.own_id, oob_id=entry.oob_id, oob_type=entry.oob_type)

    @staticmethod
    def claimed_id(choices):
        """Return the own ID that the change stores, or None."""
        return choices.own_id


@intent.register
@dataclass(frozen=True)
class ChangeOOB:
    """Replace or clear the OOB controller of the object on the server, and clear the server's port IDs in its scope."""

    RESOURCE = intent.Resource.MAPPING_LIFECYCLE
    ACTION = "change_oob"
    ROLE = MappingRole.OOB

    identity: HostChangeIdentity
    choices: ChangeOOBChoices
    assumptions: ClaimingHostChangeAssumptions
    effects: ChangeOOBEffects

    def claims(self):
        """Take the entry of the object on the server, and the new OOB controller ID in the device space."""
        oob_id = self.effects.oob_id
        return (_entry_claim(self.identity), *((_identity_claim(self.identity, oob_id),) if oob_id else ()))

    @staticmethod
    def target(entry, choices):
        """Return the entry after the change: the own ID as it is, and the new OOB controller."""
        oob_type = choices.oob_type if choices.oob_id is not None else None
        return ServerState(entry.server, own_id=entry.own_id, oob_id=choices.oob_id, oob_type=oob_type)

    @staticmethod
    def claimed_id(choices):
        """Return the OOB controller ID that the change stores, or None."""
        return choices.oob_id


HOST_CHANGES = {operation.ACTION: operation for operation in (Unlink, Relink, ChangeOOB)}


def _text(value):
    return value if value is None or isinstance(value, str) else str(value)


def build_host_change(cls, obj, server_key, choices, *, lock=False):
    """
    Return the host change operation of *obj* for the signed *choices*, its interface scope, and its verdict.

    The assessment and the rebuild both call this, so an operation compares equal only when the
    stored entry, the identity verdict, the chassis membership, the refused interface values and the
    cascade are the same. With *lock*, the caller locked the owner rows, and the scope's interface rows are locked.

    Args:
        cls (type): ``Unlink``, ``Relink`` or ``ChangeOOB``.
        obj (Device | VirtualMachine): The object, as the caller read it.
        server_key (str): The server.
        choices: The choices of *cls*.
        lock (bool): Lock the scope's interface rows.

    Returns:
        tuple: The operation, its ``HostChangeScope``, and the ``Verdict`` on the ID that it stores (None without one).

    """
    mapping = read_mapping(obj)
    entry = host_entry(obj, server_key)
    stored = mapping.server(server_key)
    target = cls.target(entry, choices)
    scope = host_change_scope(obj, server_key, target, lock=lock)
    verdict = None
    if (claimed := cls.claimed_id(choices)) is not None:
        slots = Slots(host=target.own_id, oob=target.oob_id)
        verdict = named_verdict(obj, server_key, cls.ROLE, choices.facts.row_facts(claimed), slots)
    refusal = verdict.reason.value if verdict is not None and verdict.reason is not None else None
    fields = {
        "scoped": mapping.container in _LINKABLE,
        "migrated": stored is not None and stored.migration.recorded,
        "entry": HostEntryBinding(
            entry.own_id, entry.oob_id, _text(entry.oob_type), stored_entry_digest(obj, server_key)
        ),
        "membership": SetBinding(len(scope.members), scope.membership_digest),
        "refused_interfaces": len(scope.refused),
    }
    cascade = SetBinding(len(scope.interfaces), scope.digest)
    identity = HostChangeIdentity(obj._meta.label_lower, obj.pk, server_key)
    assumptions = ClaimingHostChangeAssumptions(**fields, refusal=refusal)
    if cls is Unlink:
        # The write removes a preference that names the server, and a container with no server entry left.
        clears_preference = (
            release_server(obj, server_key, clear_preference=False).after.preference != mapping.preference
        )
        operation = Unlink(
            identity, choices, HostChangeAssumptions(**fields), UnlinkEffects(cascade, clears_preference)
        )
    elif cls is Relink:
        operation = Relink(identity, choices, assumptions, RelinkEffects(choices.own_id, cascade))
    else:
        operation = ChangeOOB(identity, choices, assumptions, ChangeOOBEffects(target.oob_id, target.oob_type, cascade))
    return operation, scope, verdict


def _permitted(required, user):
    by_model = defaultdict(lambda: defaultdict(set))
    for model, pk, actions in required:
        for action in actions:
            by_model[model][action].add(pk)
    return all(
        model.objects.restrict(user, action).filter(pk__in=pks).count() == len(pks)
        for model, actions in by_model.items()
        for action, pks in actions.items()
    )


def _may_see(objects, user):
    """Return whether *user* may see (view or change) each of the devices and VMs *objects*."""
    by_model = defaultdict(set)
    for obj in objects:
        by_model[type(obj)].add(obj.pk)
    return all(visible_pks(model, pks, user) == pks for model, pks in by_model.items())


def scope_permitted(scope, user):
    """Return whether *user* may see each object of the scope, and change each interface that it clears."""
    required = [(type(row.interface), row.interface.pk, ("change",)) for row in scope.interfaces]
    return _may_see(scope.members, user) and _permitted(required, user)


class HostChangeState(StrEnum):
    """What the assessment of a host change found."""

    OFFERED = "offered"
    UNCHANGED = "unchanged"
    REFUSED = "refused"
    MIGRATED = "migrated"
    INTERFACES = "interfaces"
    SCOPE = "scope"
    OWNED = "owned"
    IDENTITY = "identity"


@dataclass(frozen=True)
class HostChangeAssessment:
    """The state of one host change, the entry it replaces, its interface scope, its identity refusal, and its offer."""

    state: HostChangeState
    action: str
    server_key: str
    entry: ServerState
    choices: object
    scope: object = None
    owner: object = None
    refusal: str | None = None
    offer: intent.Offer | None = None


def host_change_action(entry, own_id, oob_id, oob_type, facts):
    """
    Return the host change that turns *entry* into the IDs an operator named, as ``(action, choices)``.

    *facts* maps each new ID to the :class:`RowFacts` of its LibreNMS device.

    Return None when the IDs remove or replace no host ID: the editor writes that change itself.
    Return ``("mixed", None)`` when they replace or clear both IDs, clear one while they change the
    other, or replace the own ID with a new OOB type: each of those is its own confirmation.
    """
    own_changes = entry.own_id is not None and own_id != entry.own_id
    oob_changes = entry.oob_id is not None and oob_id != entry.oob_id
    if own_id is None and oob_id is None:
        return (Unlink.ACTION, UnlinkChoices()) if entry.own_id is not None or entry.oob_id is not None else None
    # A relink keeps the stored OOB controller, so a new OOB type with it would be lost.
    if own_changes and (oob_changes or oob_id != entry.oob_id or (oob_type or None) != (entry.oob_type or None)):
        return "mixed", None
    if oob_changes and own_id != entry.own_id:
        return "mixed", None
    if own_changes:
        return Relink.ACTION, RelinkChoices(own_id, LinkFacts.of(facts[own_id]) if own_id is not None else None)
    if oob_changes:
        if oob_id is None:
            return ChangeOOB.ACTION, ChangeOOBChoices(None, None, None)
        return ChangeOOB.ACTION, ChangeOOBChoices(oob_id, oob_type, LinkFacts.of(facts[oob_id]))
    return None


def read_host_change_assessment(obj, server_key, action, choices, *, user, context):
    """
    Assess the host change *action* of *obj* on *server_key* with *choices*, and offer it.

    It writes nothing and locks nothing. The offer needs the stored value to be absent or
    server-scoped, a readable entry and no migration marker on the server, no legacy or invalid
    interface value in the scope, an ID that the identity rule accepts, the view or change of every scope object, and
    the change of every interface that the change clears.

    Args:
        obj (Device | VirtualMachine): The object.
        server_key (str): The server, configured or not.
        action (str): ``unlink``, ``relink`` or ``change_oob``.
        choices: The choices of the action.
        user (User): The actor, whose permissions must cover the scope.
        context (IntentContext | None): The context of the offer; None offers nothing.

    Returns:
        HostChangeAssessment: The state, and for an offered change its scope and offer.

    """
    cls = HOST_CHANGES[action]
    try:
        entry = host_entry(obj, server_key)
    except MalformedCustomFieldData:
        return HostChangeAssessment(HostChangeState.REFUSED, action, server_key, ServerState(server_key), choices)
    mapping = read_mapping(obj)
    stored = mapping.server(server_key)

    def answer(state, **extra):
        return HostChangeAssessment(state, action, server_key, entry, choices, **extra)

    # Every other refusal names the object, so an object outside the view scope refuses first.
    if not _may_see([obj], user):
        return answer(HostChangeState.SCOPE)
    if not _linkable(mapping, server_key):
        return answer(HostChangeState.REFUSED)
    if stored is not None and stored.migration.recorded:
        return answer(HostChangeState.MIGRATED)
    if cls is ChangeOOB and entry.own_id is not None and entry.own_id == entry.oob_id:
        # Without its OOB slot the ID of the controller would read as the host ID.
        return answer(
            HostChangeState.IDENTITY, refusal=f"{REFUSALS[Reason.OWN_CONTROLLER_ID]} Replace the LibreNMS ID first."
        )
    if (claimed := cls.claimed_id(choices)) is not None:
        try:
            owner = device_identity_owner(server_key, claimed, exclude_model=type(obj), exclude_pk=obj.pk)
        except AmbiguousLibreNMSIdError:
            return answer(HostChangeState.OWNED)
        if owner is not None:
            return answer(HostChangeState.OWNED, owner=owner)
    operation, scope, verdict = build_host_change(cls, obj, server_key, choices)
    if not scope.changes_host:
        return answer(HostChangeState.UNCHANGED)
    if verdict is not None and not verdict.allowed:
        return answer(HostChangeState.IDENTITY, refusal=verdict.refusal)
    # The refusal names the parent of each refused interface, so a hidden member refuses first.
    if not _may_see(scope.members, user):
        return answer(HostChangeState.SCOPE)
    if scope.refused:
        return answer(HostChangeState.INTERFACES, scope=scope)
    if not scope_permitted(scope, user):
        return answer(HostChangeState.SCOPE)
    return answer(
        HostChangeState.OFFERED,
        scope=scope,
        offer=intent.offer(operation, context) if context is not None else None,
    )
