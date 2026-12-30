"""Normal-user Windows companion package.

Importing this package does not load Windows-only libraries. Configuration and security
primitives are available on every host for deterministic tests.
"""

from .security import AppAllowlist, CommandAllowlist, CommandSpec, PathSandbox

__all__ = ["AppAllowlist", "CommandAllowlist", "CommandSpec", "PathSandbox"]
