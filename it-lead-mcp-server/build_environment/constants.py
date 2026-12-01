"""Static constants for the build-environment recipe mechanism.

No imports on purpose: these values are the single source of truth for the
gates. The emulator (KVM) is explicitly disabled for gates: our build hosts
have a two-core minimum (REQUIRED_HOST_CORES = 2) and no guaranteed
/dev/kvm, so any recipe requiring an emulator goes to needs_revision
instead of silently degrading.
"""

# Emulator (KVM) is disabled for gates: build hosts are 2-core machines
# without guaranteed /dev/kvm; running an emulator there would silently
# degrade or hang the task. Flip only on hosts provisioned for KVM.
EMULATOR_ENABLED = False

# Honest reason reported when a recipe requires the emulator.
EMULATOR_DISABLED_REASON = (
    "emulator (KVM) is disabled for gates: build hosts have 2 cores and no "
    "guaranteed /dev/kvm; keep EMULATOR_ENABLED=false or provision a KVM host"
)

# Environment variable naming the toolchain root (from .env). The root must
# NOT be under /tmp (tmpfiles cleanup has eaten toolchain clones there).
TOOLCHAIN_DIR_ENV = "BUILD_TOOLCHAIN_DIR"
DEFAULT_TOOLCHAIN_DIR = "/var/lib/mcp-buildtoolchain"

# Minimum host CPU cores (our hosts have exactly 2).
REQUIRED_HOST_CORES = 2

# Minimum free disk space (MB) required at the toolchain root.
MIN_FREE_MB = 1024

# Android SDK components this host is able to provide.
ANDROID_SDK_COMPONENTS = ("android-sdk", "platform-34", "build-tools", "platform-tools")
