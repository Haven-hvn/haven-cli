"""
JS Runtime Discovery.

Haven's JS services (``js-services/main.ts`` and everything it imports) run on
Node.js (>= 22.6.0, native TypeScript stripping via ``--experimental-strip-types``)
against dependencies installed in ``js-services/node_modules``.

Deno was retired because ``@filoz/synapse-core``'s ``supportsStreamingFetchBody()``
probe returns a false negative on Deno (FilOzone/synapse-sdk#1218), causing
streaming piece uploads to buffer the entire CAR payload in RAM and OOM-kill
the JS bridge process on memory-constrained hosts. Discovery resolves **only**
Node.js (>= 22.6.0) and fails loudly if it is unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Minimum Node.js version supporting native `--experimental-strip-types`
MIN_NODE_VERSION: tuple[int, int] = (22, 6)


class RuntimeType(Enum):
    """Supported JavaScript runtime types.

    Only ``NODE`` is supported for the shipped JS services. ``DENO`` / ``BUN``
    are retained as enum members so external code that references them keeps
    working, but they are never discovered or launched.
    """

    DENO = auto()
    NODE = auto()
    BUN = auto()


@dataclass
class RuntimeInfo:
    """Information about a discovered runtime."""

    type: RuntimeType
    executable: str
    version: Optional[str] = None
    path: Optional[Path] = None

    @property
    def display_name(self) -> str:
        """Get a display name for the runtime."""
        version_str = f" v{self.version}" if self.version else ""
        return f"{self.type.name.title()}{version_str}"


# Runtime detection order (preferred first). Only Node.js is supported.
RUNTIME_PREFERENCE = [
    RuntimeType.NODE,
]

# Executable names for each runtime
RUNTIME_EXECUTABLES = {
    RuntimeType.NODE: ["node", "nodejs"],
    RuntimeType.DENO: ["deno"],
    RuntimeType.BUN: ["bun"],
}

# Version check commands
VERSION_COMMANDS = {
    RuntimeType.NODE: ["--version"],
    RuntimeType.DENO: ["--version"],
    RuntimeType.BUN: ["--version"],
}


def parse_node_major_minor(version: Optional[str]) -> Optional[tuple[int, int]]:
    """Parse ``major.minor`` from a Node version string like ``22.12.0``."""
    if not version:
        return None
    cleaned = version.strip().lstrip("v")
    parts = cleaned.split(".")
    if len(parts) < 2:
        return None
    try:
        major = int(parts[0])
        minor = int(parts[1])
        return (major, minor)
    except ValueError:
        return None


def is_supported_node_version(version: Optional[str]) -> bool:
    """Return True if *version* meets ``MIN_NODE_VERSION`` (or cannot be parsed)."""
    parsed = parse_node_major_minor(version)
    if parsed is None:
        return False
    return parsed >= MIN_NODE_VERSION


async def discover_runtime(
    preferred: Optional[RuntimeType] = None
) -> str:
    """
    Discover the shipped JavaScript runtime (Node.js >= 22.6 only).

    Args:
        preferred: Ignored unless it is ``NODE``; retained for API
            compatibility. Deno/Bun are never returned.

    Returns:
        Path to the Node.js executable.

    Raises:
        RuntimeError: If Node.js (>= 22.6) is not found on PATH.
    """
    search_order = list(RUNTIME_PREFERENCE)
    if preferred == RuntimeType.NODE and RuntimeType.NODE in search_order:
        search_order.remove(RuntimeType.NODE)
        search_order.insert(0, RuntimeType.NODE)

    too_old: Optional[RuntimeInfo] = None

    for runtime_type in search_order:
        info = await _detect_runtime(runtime_type)
        if info:
            if runtime_type == RuntimeType.NODE and info.version is not None:
                if not is_supported_node_version(info.version):
                    too_old = info
                    continue
            logger.info(f"Discovered runtime: {info.display_name}")
            return info.executable

    if too_old is not None:
        min_ver = f"{MIN_NODE_VERSION[0]}.{MIN_NODE_VERSION[1]}.0"
        raise RuntimeError(
            f"Node.js >= {min_ver} is required to run the Haven JS services "
            f"(found Node v{too_old.version} at {too_old.executable}).\n"
            "Upgrade Node.js from https://nodejs.org (v22 LTS or newer) so "
            "native TypeScript execution (--experimental-strip-types) is available."
        )

    min_ver = f"{MIN_NODE_VERSION[0]}.{MIN_NODE_VERSION[1]}.0"
    raise RuntimeError(
        f"Node.js (>= {min_ver}) is required to run the Haven JS services. "
        "No Node.js executable ('node' or 'nodejs') was found on PATH.\n"
        "Install Node.js 22 LTS or newer from https://nodejs.org and ensure "
        "'node' is on PATH (and run 'npm ci' inside js-services/)."
    )


async def discover_all_runtimes() -> list[RuntimeInfo]:
    """
    Discover all available JavaScript runtimes.

    Only Node.js (>= 22.6) is considered supported; the returned list
    therefore contains at most one entry.
    """
    runtimes = []

    for runtime_type in RUNTIME_PREFERENCE:
        info = await _detect_runtime(runtime_type)
        if info and (info.version is None or is_supported_node_version(info.version)):
            runtimes.append(info)

    return runtimes


async def _detect_runtime(runtime_type: RuntimeType) -> Optional[RuntimeInfo]:
    """Detect a specific runtime type."""
    executables = RUNTIME_EXECUTABLES.get(runtime_type, [])

    for executable in executables:
        path = shutil.which(executable)
        if path:
            version = await _get_version(path, runtime_type)
            return RuntimeInfo(
                type=runtime_type,
                executable=path,
                version=version,
                path=Path(path)
            )

    return None


async def _get_version(executable: str, runtime_type: RuntimeType) -> Optional[str]:
    """Get the version of a runtime."""
    try:
        args = VERSION_COMMANDS.get(runtime_type, ["--version"])
        process = await asyncio.create_subprocess_exec(
            executable,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=5.0)

        output = stdout.decode().strip()

        # Parse version from output
        if runtime_type == RuntimeType.NODE:
            # Output: "v22.x.x"
            return output.lstrip("v").split()[0]
        elif runtime_type == RuntimeType.DENO:
            # Output: "deno 1.x.x"
            for line in output.split("\n"):
                if line.startswith("deno"):
                    return line.split()[1]
        elif runtime_type == RuntimeType.BUN:
            # Output: "1.x.x"
            return output.split()[0]

        return output.split()[0] if output else None

    except Exception as e:
        logger.debug(f"Failed to get version for {executable}: {e}")
        return None


def get_runtime_args(
    executable: str,
    entry_point: Path,
    debug: bool = False
) -> list[str]:
    """
    Get command-line arguments for running the JS services.

    The shipped services run on Node.js only. ``get_runtime_args`` refuses to
    build a command for a non-Node executable (such as Deno or Bun).

    Args:
        executable: Path to the runtime executable (must be ``node`` / ``nodejs``).
        entry_point: Path to the Node.js entry point (``main.ts``).
        debug: Enable debug mode (``--inspect=0``).

    Returns:
        List of command-line arguments.

    Raises:
        RuntimeError: If ``executable`` is not a Node.js binary.
    """
    exe_stem = Path(executable).stem.lower()

    if exe_stem not in ("node", "nodejs"):
        raise RuntimeError(
            f"Unsupported JS runtime {executable!r}. Haven JS services "
            "require Node.js >= 22.6.0. Deno and Bun are not supported."
        )

    return _get_node_args(executable, entry_point, debug)


def _get_node_args(
    executable: str,
    entry_point: Path,
    debug: bool = False
) -> list[str]:
    """Get Node.js command-line arguments."""
    args = [
        executable,
        "--experimental-strip-types",
        "--no-warnings=ExperimentalWarning",
    ]

    if debug:
        # Use an ephemeral port (0) so a bridge restart can never fail with
        # "Address already in use" while the previous inspector socket is in
        # TIME_WAIT. The inspector is only for humans; the Python bridge talks
        # to Node over stdio, so the specific port is irrelevant.
        args.append("--inspect=0")

    args.append(str(entry_point))

    return args


# Synchronous wrapper for simple use cases

def discover_runtime_sync(preferred: Optional[RuntimeType] = None) -> str:
    """
    Synchronous wrapper for discover_runtime.

    Args:
        preferred: Preferred runtime type (Node.js only; see discover_runtime)

    Returns:
        Path to the Node.js executable
    """
    return asyncio.run(discover_runtime(preferred))


def check_runtime_available() -> bool:
    """
    Check if the supported JavaScript runtime (Node.js >= 22.6) is available.

    Returns:
        True if Node.js is available
    """
    try:
        discover_runtime_sync()
        return True
    except RuntimeError:
        return False
