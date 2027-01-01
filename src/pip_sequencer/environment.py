"""Finding, inspecting and changing the target Python environment."""
import functools
import json
import os
import re
import shutil
import subprocess
import sys

from .packages import normalize_name

# Runs in the target environment, so it may only use the standard library.
# The first two lines keep files in the current directory from shadowing it.
_SNAPSHOT_SCRIPT = """
import sys
sys.path = [p for p in sys.path if p]
import json, os, site, sysconfig
dirs = [sysconfig.get_path("purelib"), sysconfig.get_path("platlib")]
if sys.prefix == sys.base_prefix:
    dirs += site.getsitepackages()
    if site.ENABLE_USER_SITE:
        dirs.append(site.getusersitepackages())
dirs = list(dict.fromkeys(os.path.realpath(d) for d in dirs))
try:
    from importlib import metadata
    packages = [
        [d.metadata["Name"], d.version, d.read_text("direct_url.json")]
        for d in metadata.distributions(path=dirs)
    ]
except ImportError: # Python 3.7
    import pkg_resources
    packages = [
        [d.project_name, d.version, d.get_metadata("direct_url.json") if d.has_metadata("direct_url.json") else None]
        for directory in dirs for d in pkg_resources.find_distributions(directory)
    ]
print()
print(json.dumps({"prefix": sys.prefix, "python": sys.executable, "packages": packages}))
"""


class PseqError(Exception):
    """A problem to report to the user without a traceback."""


# --- Finding the environment ---

def venv_python(directory):
    """Returns the path of the interpreter in a virtual environment directory (which may not exist)."""
    if os.name == "nt":
        return os.path.join(directory, "Scripts", "python.exe")
    return os.path.join(directory, "bin", "python")


def find_project_venv(directory):
    """Returns the interpreter of the nearest .venv in directory or its parents, or None."""
    directory = os.path.abspath(directory)
    while True:
        python = venv_python(os.path.join(directory, ".venv"))
        if os.path.exists(python):
            return python
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def resolve_python(backend="pip", explicit=None):
    """Returns the interpreter whose environment should be changed."""
    if explicit:
        if os.path.isdir(explicit):
            explicit = venv_python(explicit)
        python = shutil.which(explicit)
        if not python:
            raise PseqError(f"Python interpreter not found: {explicit}")
        return os.path.abspath(python)

    is_tool = _is_tool_environment()
    in_venv = sys.prefix != sys.base_prefix and not is_tool
    if backend == "pip" and in_venv:
        return sys.executable

    # The same order that uv uses
    candidates = []
    if os.environ.get("VIRTUAL_ENV"):
        candidates.append(venv_python(os.environ["VIRTUAL_ENV"]))
    if os.environ.get("CONDA_PREFIX") and os.environ.get("CONDA_DEFAULT_ENV") not in ("base", "root"):
        conda = os.environ["CONDA_PREFIX"]
        candidates.append(os.path.join(conda, "python.exe") if os.name == "nt" else venv_python(conda))
    candidates.append(find_project_venv(os.getcwd()))
    python = next((p for p in candidates if p and os.path.exists(p)), None)
    if python:
        return python
    if is_tool or (backend == "uv" and not in_venv):
        raise PseqError("No virtual environment found. Activate one, create one named .venv, or pass --python.")
    return sys.executable


def _is_tool_environment():
    """Tells whether pseq was installed with 'uv tool' or pipx, or runs with uvx.

    Its environment is then private, and never the one to change.
    """
    markers = ("uv-receipt.toml", "pipx_metadata.json")
    return any(os.path.exists(os.path.join(sys.prefix, m)) for m in markers) \
        or bool(re.search(r"[/\\]archive-v\d+[/\\]", sys.prefix))


# --- Inspecting it ---

def snapshot(python):
    """Returns {"prefix", "python", "packages": {name: {"version", ["source"]}}} for an interpreter."""
    try:
        result = subprocess.run(
            [python, "-c", _SNAPSHOT_SCRIPT], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, encoding="utf-8", errors="replace",
        )
    except OSError as e:
        raise PseqError(f"Could not run {python}: {e}")
    if result.returncode != 0:
        raise PseqError(f"Could not list the packages of {python}: {summarize_error(result.stderr)}")
    data = json.loads(result.stdout.strip().splitlines()[-1])

    packages = {}
    for name, version, direct_url in data["packages"]:
        if not name: # Broken installs can have no name
            continue
        package = {"version": version}
        source = _source(name, direct_url)
        if source:
            package["source"] = source
        packages.setdefault(normalize_name(name), package)
    data["packages"] = packages
    return data


def _source(name, direct_url):
    """Returns the requirement for a package installed from a URL or path, or None if from an index."""
    if not direct_url:
        return None
    info = json.loads(direct_url)
    url = info["url"]
    fragment = f"#subdirectory={info['subdirectory']}" if info.get("subdirectory") else ""
    if info.get("dir_info", {}).get("editable"):
        from urllib.parse import urlparse
        from urllib.request import url2pathname # Slow to import, and hooks run often
        return "-e " + url2pathname(urlparse(url).path)
    if "vcs_info" in info:
        vcs = info["vcs_info"]
        return f"{name} @ {vcs['vcs']}+{url}@{vcs['commit_id']}{fragment}"
    return f"{name} @ {url}{fragment}"


def install_args(name, package):
    """Returns the arguments that reinstall a package exactly as it was in a snapshot."""
    source = package.get("source")
    if not source:
        return [f"{name}=={package['version']}"]
    if source.startswith("-e "):
        return ["-e", source[3:]]
    return [source]


def diff(before, after):
    """Returns what changed between the "packages" of two snapshots."""
    return {
        "added": {n: p["version"] for n, p in after.items() if n not in before},
        "removed": {n: p["version"] for n, p in before.items() if n not in after},
        "changed": {n: [before[n]["version"], p["version"]]
                    for n, p in after.items() if n in before and before[n] != p},
    }


# --- Changing it ---

# Sandboxes of coding agents can make pip hang forever on Windows, in two ways:
# - tempfile retries almost endlessly in folders where it may not create files, such as pip's cache.
# - Recent Python versions give temporary folders permissions that lock out the sandboxed process itself.
# This exits with 1 if either is the case. It runs in the target environment, like the snapshot script.
_SANDBOX_CHECK_SCRIPT = """
import os, shutil, sys, tempfile
tempfile.TMP_MAX = 100

def is_writable(directory):
    while not os.path.isdir(directory) and os.path.dirname(directory) != directory:
        directory = os.path.dirname(directory)
    path = os.path.join(directory, "pseq-check-%d" % os.getpid())
    try:
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY))
        os.remove(path)
    except OSError:
        return False
    return True

cache = os.environ.get("PIP_CACHE_DIR") or os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "pip", "cache")
try:
    temp = tempfile.mkdtemp()
except OSError:
    sys.exit(1)
ok = is_writable(temp) and is_writable(os.path.abspath(cache))
shutil.rmtree(temp, ignore_errors=True)
sys.exit(0 if ok else 1)
"""

# Contains a sitecustomize.py that avoids both, in pip and the processes that it starts
_SANDBOX_FIX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sandbox")

# For checks only: stopping an actual change could leave it half done
CHECK_TIMEOUT = 600
CHECK_TIMEOUT_VARIABLE = "PSEQ_CHECK_TIMEOUT"


@functools.lru_cache(maxsize=None)
def _is_sandboxed(python):
    """Tells whether pip would hang, because it can't write to its cache or temporary folders."""
    if os.name != "nt": # Elsewhere, pip gets an error at once and copes with it
        return False
    result = subprocess.run([python, "-c", _SANDBOX_CHECK_SCRIPT], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.returncode == 1

def is_uv_available():
    return shutil.which("uv") is not None


def run_backend(backend, python, action, args, check=False):
    """Runs 'pip <action>' or 'uv pip <action>'. Returns (exit code, combined output).

    With check, the command must not change anything, and is stopped if it takes too long.
    """
    args = list(args)
    # Output is captured, so a prompt for credentials would wait forever without being seen
    env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1", PYTHONIOENCODING="utf-8")
    if backend == "uv":
        uv = shutil.which("uv")
        if not uv:
            raise PseqError("Backend 'uv' was requested, but 'uv' is not in your PATH. Install uv or use the 'pip' backend.")
        command = [uv, "pip", action, "--python", python] + args
    else:
        command = [python, "-m", "pip", action] + args

    print(redact(f"Running command via {backend}: {' '.join(command)}"), flush=True)
    if backend == "pip" and _is_sandboxed(python):
        print("pip can't write to its cache or temporary folders, so it runs without a cache and with adjusted "
              "folder permissions.", flush=True)
        env["PIP_NO_CACHE_DIR"] = "1"
        env["PYTHONPATH"] = os.pathsep.join(p for p in (_SANDBOX_FIX_DIR, env.get("PYTHONPATH")) if p)
    timeout = float(os.environ.get(CHECK_TIMEOUT_VARIABLE) or CHECK_TIMEOUT) if check else None
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, encoding="utf-8", errors="replace", env=env, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise PseqError(f"Stopped before changing anything: {backend} didn't finish checking the packages within "
                        f"{timeout:g} seconds. They may still be available. To wait longer, set "
                        f"{CHECK_TIMEOUT_VARIABLE} to a number of seconds.")
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    return result.returncode, f"{result.stdout}\n{result.stderr}"


# --- Reporting ---

_ERROR_LINE = re.compile(r"^\s*(ERROR: |error: |× )")


def redact(text):
    """Hides credentials in URLs, because history files are meant to be committed."""
    return re.sub(r"(\w+://)[^/\s@'\"]+@", r"\1***@", text)


def find_error(output):
    """Returns the error lines printed by pip or uv, or None."""
    lines = [line.strip() for line in output.splitlines() if _ERROR_LINE.match(line)]
    return redact("\n".join(lines[:3]))[:500] or None


def summarize_error(output):
    """Like find_error, but falls back to the last line of output."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return find_error(output) or (redact(lines[-1])[:500] if lines else "No output")
