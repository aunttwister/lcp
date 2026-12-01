"""Install and remove the Antigravity CLI (``agy``) inside the container.

The Gemini subscription plugin drives ``agy`` as a subprocess. That binary is
280 MB and most deployments never touch it, so it is not baked into the image:
it is provisioned when the Gemini plugin is turned on and deleted when it is
turned off.

Location matters. The binary lands under the data volume
(``LCP_TOOLS_DIR``, default ``/app/data/tools/bin``) — not ``/usr/local/bin`` —
so a container rebuild does not silently drop it, and a toggle off really does
remove it from the deployment. Credential state is purged with it: an off
switch must not leave a Google token behind in a container nobody is watching.

The installer itself is Google's own bootstrap script, fetched at run time and
executed with a throwaway HOME so it cannot rewrite shell profiles.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

INSTALLER_URL = "https://antigravity.google/cli/install.sh"

#: Where the binary lives. Under the data volume so it survives a rebuild and
#: can be removed by an operator without touching the image.
TOOLS_DIR = Path(os.environ.get("LCP_TOOLS_DIR", "/app/data/tools/bin"))

#: Where agy keeps its token profile, in the order it has been observed to use.
CREDENTIAL_PATHS = (
    ".antigravity",
    ".config/antigravity",
    ".gemini",
)

_INSTALL_LOCK = threading.Lock()


class AgyToolError(RuntimeError):
    """Install/uninstall failed in a way the operator has to see."""


@dataclass
class ToolStatus:
    name: str
    installed: bool
    path: str
    version: Optional[str] = None
    detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def binary_path(tools_dir: Optional[Path] = None) -> Path:
    return Path(tools_dir or TOOLS_DIR) / "agy"


def home_dir(tools_dir: Optional[Path] = None) -> Path:
    """Credential HOME for agy, kept inside the tools dir so it is disposable."""
    return Path(tools_dir or TOOLS_DIR).parent / "home"


def _run(cmd: list[str], env: dict, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 — fixed argv, no shell
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=120) as resp:  # noqa: S310 — fixed https URL
        dest.write_bytes(resp.read())


def version(tools_dir: Optional[Path] = None) -> Optional[str]:
    """Return the installed version string, or None when it cannot be run."""
    binary = binary_path(tools_dir)
    if not binary.exists():
        return None
    try:
        proc = _run([str(binary), "--version"], env=_child_env(tools_dir), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or proc.stderr or "").strip().splitlines()
    return out[0].strip() if out else ""


def _child_env(tools_dir: Optional[Path] = None) -> dict:
    env = dict(os.environ)
    env["HOME"] = str(home_dir(tools_dir))
    env["PATH"] = f"{binary_path(tools_dir).parent}:{env.get('PATH', '')}"
    return env


def child_env(tools_dir: Optional[Path] = None) -> dict:
    """Public env for spawning agy: credential HOME + binary dir on PATH.

    This is the SAME environment the ACP client must launch agy with, so the
    sign-in state the operator created is the sign-in state the turn uses.
    """
    return _child_env(tools_dir)


def status(tools_dir: Optional[Path] = None) -> ToolStatus:
    binary = binary_path(tools_dir)
    installed = binary.exists() and os.access(binary, os.X_OK)
    ver = version(tools_dir) if installed else None
    return ToolStatus(
        name="agy",
        installed=bool(installed and ver is not None),
        path=str(binary),
        version=ver,
        detail="" if installed else "not installed",
    )


def install(tools_dir: Optional[Path] = None, timeout: int = 900) -> ToolStatus:
    """Provision agy. Idempotent: an already-working binary is left alone."""
    target = Path(tools_dir or TOOLS_DIR)
    with _INSTALL_LOCK:
        current = status(target)
        if current.installed:
            return current

        target.mkdir(parents=True, exist_ok=True)
        home_dir(target).mkdir(parents=True, exist_ok=True)

        tmp = Path(tempfile.mkdtemp(prefix="agy-install-"))
        script = tmp / "install.sh"
        try:
            _download(INSTALLER_URL, script)
        except Exception as exc:  # noqa: BLE001 — network failure is reported, not retried blindly
            shutil.rmtree(tmp, ignore_errors=True)
            raise AgyToolError(f"could not download the Antigravity CLI installer: {exc}") from exc

        env = _child_env(target)
        env["HOME"] = str(home_dir(target))
        try:
            proc = _run(["bash", str(script), "-d", str(target)], env=env, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise AgyToolError(f"agy install timed out after {timeout}s") from exc
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-800:]
            raise AgyToolError(f"agy installer failed (exit {proc.returncode}): {tail}")

        after = status(target)
        if not after.installed:
            raise AgyToolError(
                "agy installer reported success but the binary does not run — "
                f"path {after.path}"
            )
        logger.info("agy_installed", extra={"version": after.version})
        return after


def uninstall(tools_dir: Optional[Path] = None) -> dict:
    """Remove the binary and every credential path agy could have written.

    Returns what was actually removed so the caller can report it rather than
    claim a clean uninstall it did not perform.
    """
    target = Path(tools_dir or TOOLS_DIR)
    removed: list[str] = []

    binary = binary_path(target)
    if binary.exists():
        binary.unlink()
        removed.append(str(binary))

    home = home_dir(target)
    for rel in CREDENTIAL_PATHS:
        path = home / rel
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(str(path))
        elif path.exists():
            path.unlink()
            removed.append(str(path))

    # A binary left in the image or a stray PATH entry would defeat the
    # toggle, so report it instead of pretending the container is clean.
    leftovers = [p for p in ("/usr/local/bin/agy", "/root/.local/bin/agy") if Path(p).exists()]
    logger.info("agy_uninstalled", extra={"removed": removed, "leftovers": leftovers})
    return {"removed": removed, "leftovers": leftovers}
