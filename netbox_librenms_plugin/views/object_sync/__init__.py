"""Views backing the LibreNMS sync tabs on Device and VM detail pages."""

from .cache_status import (
    InterfaceDiagnosticsView,
    InterfaceTypeHelpView,
    NetBoxOnlyInterfacesView,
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
    InterfaceMembersView,
    InterfaceOptionView,
    InterfaceRowView,
    InterfaceSelectionView,
    InterfaceVLANsView,
)
from .vms import (
    VMInterfaceTableView,
    VMIPAddressTableView,
    VMLibreNMSSyncView,
)
