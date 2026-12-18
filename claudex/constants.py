"""Central constants for claudex."""

import sys
from pathlib import Path

# Claudex home directory
CLAUDEX_HOME = Path.home() / ".claudex"
PROFILES_DIR = CLAUDEX_HOME / "profiles"
SHARED_DIR = CLAUDEX_HOME / "shared"
FLEET_DIR = CLAUDEX_HOME / "fleet"
GLOBAL_CONFIG_FILE = CLAUDEX_HOME / "config.toml"

# Runtime state files (written by Python, sourced by shell)
ACTIVE_PROFILE_FILE = CLAUDEX_HOME / ".active_profile"
CURRENT_ENV_BASH = CLAUDEX_HOME / ".current_env"       # bash/zsh: export VAR=value
CURRENT_ENV_PWSH = CLAUDEX_HOME / ".current_env.ps1"   # PowerShell: $env:VAR = value

# Claude Code env var
CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"

# Pid of the `claudex run` supervisor, exported only to the claude it hosts
ENV_SUPERVISOR = "CLAUDEX_SUPERVISOR"

# Credential storage
CREDENTIAL_SERVICE = "claudex"

# Sharing server a login machine falls back to for `auth fulfill <code>` when it
# has none configured (it needs no account there)
DEFAULT_SHARING_ENDPOINT = "https://codder.cc"

# Shell integration marker (used to detect existing installs)
SHELL_MARKER_BEGIN = "# >>> claudex shell integration >>>"
SHELL_MARKER_END   = "# <<< claudex shell integration <<<"

# Shared resources (can be symlinked across profiles)
SHAREABLE_RESOURCES = [
    "settings.json",
    "mcp_servers.json",
    "CLAUDE.md",
    "commands",
    "skills",
    "plugins",
]

# Platform detection
IS_WINDOWS = sys.platform == "win32"
IS_MACOS   = sys.platform == "darwin"
IS_LINUX   = sys.platform.startswith("linux")

# Claude binary name (platform-aware)
CLAUDE_BIN = "claude.exe" if IS_WINDOWS else "claude"
