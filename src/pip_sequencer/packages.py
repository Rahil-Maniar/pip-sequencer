"""Helpers for reading package names from install arguments."""
import os
import re

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

# pip/uv options whose value is a separate argument, so it isn't mistaken for a package.
# -r/--requirement is handled separately because its file is read for package names.
OPTIONS_WITH_VALUE = frozenset("""
    -c --constraint --constraints -e --editable -t --target -i --index-url --extra-index-url
    -f --find-links --python -p --python-version --python-platform --platform --implementation
    --abi --root --prefix --src --upgrade-strategy -P --upgrade-package --reinstall-package
    -C --config-settings --config-setting --global-option --no-binary --only-binary
    --progress-bar --report --root-user-action --timeout --retries --proxy --cert
    --client-cert --trusted-host --allow-insecure-host --log --cache-dir --exists-action
    --index --default-index --index-strategy --keyring-provider --resolution --prerelease
    --exclude-newer --link-mode --override --overrides --extra --group --use-feature
    --use-deprecated
""".split())


def normalize_name(name):
    """Normalizes a package name so that e.g. Foo_Bar and foo-bar compare equal."""
    return str(canonicalize_name(name))


def parse_requested_names(args, cwd=""):
    """Returns the normalized package names requested by install/uninstall arguments, in order.

    Requirements files are looked up relative to cwd.
    """
    names = []
    args = iter(args)
    for arg in args:
        if arg in ("-r", "--requirement", "--requirements"):
            names.extend(_names_from_file(next(args, ""), cwd))
        elif arg.startswith(("--requirement=", "--requirements=")):
            names.extend(_names_from_file(arg.split("=", 1)[1], cwd))
        elif arg.startswith("-r"):
            names.extend(_names_from_file(arg[2:], cwd))
        elif arg in OPTIONS_WITH_VALUE:
            next(args, None)
        elif not arg.startswith("-"):
            names.extend(_name_from_spec(arg))
    return list(dict.fromkeys(names))


def _name_from_spec(spec):
    """Returns the name in a requirement as a list: empty if unparseable or not for this platform."""
    try:
        req = Requirement(spec)
    except InvalidRequirement:
        print(f"Info: Could not read a package name from '{spec}'. Its version will not be recorded.")
        return []
    if req.marker and not req.marker.evaluate({"extra": ""}):
        return []
    return [normalize_name(req.name)]


def _names_from_file(path, cwd, seen=()):
    """Returns the package names listed in a requirements file, following nested -r lines."""
    if "://" not in path:
        path = os.path.abspath(os.path.join(cwd, path))
    if path in seen:
        return []
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            content = f.read()
    except (OSError, UnicodeDecodeError) as e:
        print(f"Warning: Could not read requirements file '{path}'. Its packages will not be recorded. Error: {e}")
        return []

    names = []
    for line in re.sub(r"\\\n", " ", content).splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        nested = re.match(r"(?:-r|--requirement)(?:\s*=\s*|\s*)(.+)$", line)
        if nested:
            names.extend(_names_from_file(nested.group(1).strip(), os.path.dirname(path), seen + (path,)))
        elif line and not line.startswith("-"):
            # Drop per-requirement options such as --hash
            names.extend(_name_from_spec(re.split(r"\s--", line, maxsplit=1)[0].strip()))
    return names
