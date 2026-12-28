"""Views backing the LibreNMS sync tabs on Device and VM detail pages."""

from .cache_status import (
    InterfaceTypeHelpView,
    SyncCacheFragmentView,
    SyncCacheStatusView,
    SyncTabFilterView,
)
from .devices import (
    DeviceCableTableView,
    DeviceInterfaceTableView,
    DeviceIPAddressTableView,
    DeviceLibreNMSSyncView,
    DeviceModuleTableView,
    DeviceVLANTableView,
    SingleModuleVerifyView,
)
from .identity_banner import IdentityBannerView
from .interface_draft import (
    InterfaceChoiceView,
    InterfaceClearView,
    InterfaceDiagnosticsView,
    InterfaceMembersView,
    InterfaceOptionView,
    InterfaceRowView,
    InterfaceSelectionView,
    InterfaceVLANsView,
    NetBoxOnlyInterfacesView,
)
from .vms import (
    VMInterfaceTableView,
    VMIPAddressTableView,
    VMLibreNMSSyncView,
)
