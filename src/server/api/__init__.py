"""Entity-owned HTTP endpoint mixins for LCPHandler."""

from .health import HealthEndpoints
from .providers import ProviderEndpoints
from .profiles import ProfileEndpoints, KeyEndpoints
from .spend import AlertEndpoints, BudgetEndpoints, PluginEndpoints, UsageEndpoints
from .settings import SettingsEndpoints
from .pages import DashboardEndpoints, MemoryEndpoints, WorkEndpoints, EvidenceEndpoints

__all__ = [
    "HealthEndpoints",
    "ProviderEndpoints",
    "ProfileEndpoints",
    "KeyEndpoints",
    "AlertEndpoints",
    "BudgetEndpoints",
    "PluginEndpoints",
    "UsageEndpoints",
    "SettingsEndpoints",
    "DashboardEndpoints",
    "MemoryEndpoints",
    "WorkEndpoints",
    "EvidenceEndpoints",
]
