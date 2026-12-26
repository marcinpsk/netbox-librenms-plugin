"""Compare VLAN source facts with the NetBox VLANs visible to the caller, and offer the VLAN operations."""

from dataclasses import dataclass
from enum import StrEnum

from netbox_librenms_plugin import confirmation_intent as intent
from netbox_librenms_plugin.acquisition.registry import Resource
from netbox_librenms_plugin.constants import LIBRENMS_VLAN_STATE_ACTIVE
from netbox_librenms_plugin.utils import (
    coerce_model_pk,
    index_vlan_source_rows,
    normalize_vlan_vid,
    vlan_source_namer,
)

# The status of every VLAN that a sync creates.
CREATED_VLAN_STATUS = "active"

# The choice of the global scope. A group choice is "group:<pk>"; no choice (None) takes the automatic rule.
GLOBAL = "global"
_GROUP_PREFIX = "group:"


def scope_choice(group):
    """Return the choice value that names the scope of the VLAN group pk *group*; None is the global scope."""
    return GLOBAL if group is None else f"{_GROUP_PREFIX}{group}"


def choice_group(choice):
    """
    Return the VLAN group pk that a choice value names, or None for the global scope.

    Raises:
        ValueError: *choice* is not a choice value.

    """
    if choice == GLOBAL:
        return None
    group = coerce_model_pk(choice.removeprefix(_GROUP_PREFIX)) if isinstance(choice, str) else None
    if group is None or scope_choice(group) != choice:
        raise ValueError(f"{choice!r} names no VLAN scope.")
    return group


class VLANState(StrEnum):
    """How a VID resolves in NetBox."""

    RESOLVED = "resolved"
    # The scope is known, and no VLAN of it has the VID.
    MISSING = "missing"
    # Several groups match the VID equally well (no scope), or several VLANs of one scope have the VID.
    AMBIGUOUS = "ambiguous"
    # The chosen group is not in the scope of the owner, or the user cannot view it.
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class VLANResolution:
    """The NetBox scope and VLAN of one VID: what a row shows is what its operation writes."""

    state: VLANState
    # The choice value of the scope, or None when the automatic rule finds no single scope.
    scope: str | None
    # The NetBox VLAN, only when the VID is resolved.
    vlan: object = None


def resolve_vlan(vid, choice, groups, vlans):
    """
    Resolve one VID in NetBox, for one choice of its scope.

    Without a choice, the most specific group that has the VID wins, and a VID that no group has goes to the
    global scope. A choice is final: the VID never resolves in another scope.

    Args:
        vid (int): The canonical VID.
        choice (str | None): The choice value of the scope (:data:`GLOBAL` or ``group:<pk>``), or None.
        groups (Mapping[int, float]): The specificity rank (:func:`group_ranks`) of each group that is in the
            scope of the owner and in the view scope of the user, by pk.
        vlans (Mapping[int, Iterable[VLAN]]): The NetBox VLANs by VID.

    Returns:
        VLANResolution: The state, the scope and the VLAN.

    Raises:
        ValueError: *choice* is not a choice value.

    """
    candidates = vlans.get(vid, ())
    if choice is None:
        holders = {vlan.group_id for vlan in candidates if vlan.group_id in groups}
        best = min((groups[group] for group in holders), default=None)
        nearest = [group for group in holders if groups[group] == best]
        if len(nearest) > 1:
            return VLANResolution(VLANState.AMBIGUOUS, None)
        group = nearest[0] if nearest else None
    else:
        group = choice_group(choice)
        if group is not None and group not in groups:
            return VLANResolution(VLANState.UNAVAILABLE, choice)
    scope = scope_choice(group)
    targets = [vlan for vlan in candidates if vlan.group_id == group]
    if len(targets) > 1:
        return VLANResolution(VLANState.AMBIGUOUS, scope)
    if not targets:
        return VLANResolution(VLANState.MISSING, scope)
    return VLANResolution(VLANState.RESOLVED, scope, targets[0])


@dataclass(frozen=True)
class VLANIdentity:
    """The source VID that one VLAN operation synchronizes."""

    vid: int


@dataclass(frozen=True)
class VLANChoices:
    """The VLAN group the operator chose for the VID; None is the global scope."""

    group: int | None


@dataclass(frozen=True)
class VLANTarget:
    """The NetBox VLAN that holds the VID in the chosen scope."""

    pk: int
    vid: int
    group: int | None
    name: str


@dataclass(frozen=True)
class VLANAssumptions:
    """The target VLAN the operation acts on, or None when no VLAN holds the VID in the chosen scope."""

    target: VLANTarget | None


@dataclass(frozen=True)
class VLANCreateEffects:
    """The VLAN that a create adds."""

    vid: int
    group: int | None
    name: str
    status: str


@dataclass(frozen=True)
class VLANUpdateEffects:
    """The name that an update gives the target VLAN."""

    vlan: int
    name: str


def _vid_claim(group, vid, *, writes):
    """Claim the VID in a scope: NetBox keeps it unique in a group; only this writer's advisory lock guards a global VID."""
    return intent.Claim(f"ipam.vlan.vid:{scope_choice(group)}:{vid}", writes)


def _name_claim(group, name, *, releases=False):
    """Claim a name in a group, where NetBox keeps VLAN names unique; global names have no such constraint."""
    return () if group is None else (intent.Claim(f"ipam.vlan.name:{group}:{name}", True, releases),)


@intent.register
@dataclass(frozen=True)
class VLANCreate:
    """Create the VLAN of a source VID in the chosen scope, where no VLAN holds the VID."""

    RESOURCE = intent.Resource.VLAN
    ACTION = "create"

    identity: VLANIdentity
    choices: VLANChoices
    assumptions: VLANAssumptions
    effects: VLANCreateEffects

    def claims(self):
        """Take the VID in its scope, and the name in its group."""
        effects = self.effects
        return (_vid_claim(effects.group, effects.vid, writes=True), *_name_claim(effects.group, effects.name))


@intent.register
@dataclass(frozen=True)
class VLANUpdate:
    """Give the VLAN that holds a source VID in the chosen scope the proposed name."""

    RESOURCE = intent.Resource.VLAN
    ACTION = "update"

    identity: VLANIdentity
    choices: VLANChoices
    assumptions: VLANAssumptions
    effects: VLANUpdateEffects

    @property
    def renames(self):
        """Return whether the update changes the name of the target VLAN."""
        return self.effects.name != self.assumptions.target.name

    def claims(self):
        """Read the target VLAN; a rename also writes it, releases its old name and takes the new one."""
        target = self.assumptions.target
        claims = (
            _vid_claim(target.group, target.vid, writes=False),
            intent.Claim(f"ipam.vlan:{target.pk}", self.renames),
        )
        if not self.renames:
            return claims
        return (
            *claims,
            *_name_claim(target.group, target.name, releases=True),
            *_name_claim(target.group, self.effects.name),
        )


# The changed fact that each state without an operation names.
_NO_OPERATION = {VLANState.AMBIGUOUS: "target.ambiguous", VLANState.UNAVAILABLE: "target.group"}


def build_operation(*, vid, name, resolution):
    """
    Return the operation that synchronizes one source VID into its resolved scope.

    Args:
        vid (int): The canonical source VID.
        name: The name that the VLAN name rules propose for the source row.
        resolution (VLANResolution): Where the VID resolves in NetBox.

    Returns:
        VLANCreate | VLANUpdate | Unavailable: The operation, or the reason that no operation exists.

    """
    if (reason := _NO_OPERATION.get(resolution.state)) is not None:
        return intent.Unavailable(reason)
    group = choice_group(resolution.scope)
    identity, choices = VLANIdentity(vid), VLANChoices(group)
    # A source name that is not text has no valid NetBox name, so the writer refuses it as invalid.
    proposed = name if isinstance(name, str) else ""
    if resolution.state is VLANState.MISSING:
        return VLANCreate(
            identity, choices, VLANAssumptions(None), VLANCreateEffects(vid, group, proposed, CREATED_VLAN_STATUS)
        )
    target = resolution.vlan
    return VLANUpdate(
        identity,
        choices,
        VLANAssumptions(VLANTarget(target.pk, target.vid, target.group_id, target.name)),
        VLANUpdateEffects(target.pk, proposed),
    )


@dataclass(frozen=True)
class VLANAssessment:
    """Compared rows, each with the token of the operation it offers, and the source identities."""

    rows: list
    source_by_vid: dict
    invalid_rows: list


def assess(snapshot, *, subject, groups, vlans, context, choices=None, vids=None):
    """
    Assess VLAN rows and offer each row's operation, without HTTP, cache access or writes.

    Args:
        snapshot: The VLAN source snapshot.
        subject: The device that owns the snapshot.
        groups (Iterable[VLANGroup]): The VLAN groups in the scope of the subject that the user may view.
        vlans (Mapping[int, Iterable[VLAN]]): The NetBox VLANs that the user may view, by VID.
        context (IntentContext | None): The context the offers belong to. None offers nothing.
        choices (dict[int, str] | None): The choice value of the scope by VID, in place of the automatic rule.
        vids (set | None): Assess only these VIDs.

    Returns:
        VLANAssessment: Each row carries ``confirmation_intent``, its token or None.

    """
    source = snapshot.value(Resource.VLANS, "vlans")
    indexed, invalid = index_vlan_source_rows(source)
    rows = compare_rows(source, groups=groups, vlans=vlans, subject=subject, choices=choices, vids=vids)
    for row in rows:
        operation = row["operation"]
        offered = context is not None and operation is not None and not isinstance(operation, intent.Unavailable)
        row["confirmation_intent"] = intent.offer(operation, context).token if offered else None
    return VLANAssessment(rows, indexed, invalid)


def compare_vlan(netbox_vlan, name):
    """Return the existence and name comparison used by the tab and verify endpoint."""
    return {
        "exists_in_netbox": netbox_vlan is not None,
        "netbox_vlan_name": netbox_vlan.name if netbox_vlan is not None else None,
        "name_matches": netbox_vlan.name == name if netbox_vlan is not None else False,
    }


def compare_rows(librenms_vlans, *, groups, vlans, subject, choices=None, vids=None):
    """
    Compare LibreNMS VLANs against the NetBox VLANs available to the device.

    Args:
        librenms_vlans: List of VLAN dicts from LibreNMS
        groups: The VLAN groups in the scope of the device that the user may view
        vlans: The NetBox VLANs that the user may view, by VID
        subject: NetBox Device object
        choices: The choice value of the scope by VID, in place of the automatic rule
        vids: Compare only the rows of these VIDs

    Adds comparison flags:
    - resolution: the ``VLANState`` of the VID, or None for a row without a usable VID
    - scope: the choice value of the scope the row synchronizes into, or None when no single scope is known
    - exists_in_netbox: bool
    - netbox_vlan_group: VLANGroup name or None
    - name_matches: bool
    - operation: the row's operation, an Unavailable reason, or None for a row without a usable VID

    """
    choices = choices or {}
    ranks = group_ranks(groups, subject)

    rows_by_vid, _invalid_rows = index_vlan_source_rows(librenms_vlans)
    source_name = vlan_source_namer(subject)
    compared = []
    for vlan in librenms_vlans:
        raw_vid = vlan.get("vlan_vlan")
        canonical_vid = normalize_vlan_vid(raw_vid)
        if vids is not None and canonical_vid not in vids:
            continue
        if canonical_vid is None:
            vid_error = "Invalid VID"
        elif canonical_vid not in rows_by_vid:
            vid_error = "Duplicate VID"
        else:
            vid_error = None
        vid = canonical_vid if vid_error is None else None
        name = source_name(vlan, vid)

        resolution = resolve_vlan(vid, choices.get(vid), ranks, vlans) if vid is not None else None
        netbox_vlan = resolution.vlan if resolution is not None else None

        compared.append(
            {
                "vlan_id": vid,
                "raw_vlan_id": raw_vid,
                "vid_error": vid_error,
                "name": name,
                "librenms_name": vlan.get("vlan_name"),
                "type": vlan.get("vlan_type", "ethernet"),
                "state": vlan.get("vlan_state", LIBRENMS_VLAN_STATE_ACTIVE),
                **compare_vlan(netbox_vlan, name),
                "netbox_vlan_id": netbox_vlan.pk if netbox_vlan else None,
                "netbox_vlan_group": netbox_vlan.group.name if netbox_vlan and netbox_vlan.group else None,
                "netbox_vlan_group_id": netbox_vlan.group.pk if netbox_vlan and netbox_vlan.group else None,
                "resolution": resolution.state if resolution is not None else None,
                "scope": resolution.scope if resolution is not None else None,
                "operation": build_operation(vid=vid, name=name, resolution=resolution) if resolution else None,
            }
        )

    return compared


def group_ranks(groups, device):
    """
    Return the specificity rank of each VLAN group for *device*, by group pk; the lowest rank is the most specific.

    The order: the rack, the location and its ancestors, the site, the site group and its ancestors, the
    region and its ancestors, and then a group without a scope. A closer ancestor ranks before a farther one.
    A group of another scope ranks last.
    """
    from dcim.models import Location, Rack, Region, Site, SiteGroup
    from django.contrib.contenttypes.models import ContentType

    site = getattr(device, "site", None)
    scopes = (
        (Rack, [getattr(device, "rack", None)]),
        (Location, ancestors(getattr(device, "location", None))),
        (Site, [site]),
        (SiteGroup, ancestors(site.group if site else None)),
        (Region, ancestors(site.region if site else None)),
    )
    ranks = {}
    for model, objects in scopes:
        content_type = ContentType.objects.get_for_model(model)
        for obj in objects:
            if obj is not None:
                ranks[(content_type.pk, obj.pk)] = len(ranks)
    unscoped = len(ranks)
    return {
        group.pk: unscoped
        if group.scope_type_id is None
        else ranks.get((group.scope_type_id, group.scope_id), float("inf"))
        for group in groups
    }


def select_most_specific_group(groups, device):
    """
    Return the most specific of the VLAN *groups* for *device* (see :func:`group_ranks`), or None when several tie.

    Args:
        groups: List of VLANGroup objects that all contain the same VID
        device: NetBox Device object

    Returns:
        VLANGroup or None if no clear winner (e.g., multiple groups at same priority level)

    """
    if not device or not groups:
        return None
    ranks = group_ranks(groups, device)
    best = min(ranks.values())
    nearest = [group for group in groups if ranks[group.pk] == best]
    return nearest[0] if len(nearest) == 1 else None


def ancestors(obj):
    """
    Get all ancestors of a hierarchical object (location, region, site group).

    Returns list including the object itself and all parents up to root.

    Args:
        obj (Location | Region | SiteGroup | None): The hierarchical object, or None.

    Returns:
        list: The object and all parents up to the root, or an empty list for None.

    """
    ancestors = []
    current = obj
    while current is not None:
        ancestors.append(current)
        current = getattr(current, "parent", None)
    return ancestors
