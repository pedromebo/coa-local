"""Hooks for Python processes started by launcher/launch.py: name aliases (COA_HOST_ALIASES)
and keyword defaults for local timings (COA_KWDEFAULTS).

Cloud Map gives every per-namespace VKG service its own DNS name,
``vkg-<namespace>.<services namespace>``, and Serve derives that name from VKG_ENDPOINT.
Docker's DNS has no wildcard names, and locally one container (vkg, vkg-manager) serves
every namespace, routing by the Host header. So, in the process only, names that match
a pattern resolve as another name:

    COA_HOST_ALIASES="^vkg-[^.]+\\.coa-dev-services\\.local$=vkg"

The Host header (and so the manager's routing) keeps the original name.

Some time budgets are written for Bedrock's latency and are not settings: Serve's router
gives its Haiku call 5 s (a default argument), and a local model sharing the GPU with the
other calls of the same request needs a few more. COA_KWDEFAULTS changes the default of a
keyword-only argument once its module is imported, without touching COA's files:

    COA_KWDEFAULTS="coa_serve.router.classifier:BedrockIntentClassifier.__init__:timeout_s=20"

(module:qualified name:argument=JSON value, several separated by ";"). An entry that no
longer matches the code is reported on stderr and ignored.

Some fixes need a different query text, which a default argument cannot give.
COA_SOURCE_PATCHES names patches from pyhooks/source_patches.py; each one edits a module's
source (exact snippets or regexes) as it is imported, without touching the installed file:

    COA_SOURCE_PATCHES="neo4j-entity-labels"

A module whose edits no longer all match the code is reported on stderr and loads
unpatched.

Python picks this module up on start when its directory is on PYTHONPATH, which the
launcher does when COA_HOST_ALIASES, COA_KWDEFAULTS or COA_SOURCE_PATCHES is set.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import json
import os
import re
import socket
import sys

_RULES = []
for _item in filter(None, os.environ.get("COA_HOST_ALIASES", "").split(";")):
    _pattern, _, _target = _item.rpartition("=")
    if _pattern and _target:
        _RULES.append((re.compile(_pattern), _target))

if _RULES:
    _getaddrinfo = socket.getaddrinfo

    def _aliased_getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        name = host.decode() if isinstance(host, bytes) else host
        if isinstance(name, str):
            for pattern, target in _RULES:
                if pattern.match(name):
                    return _getaddrinfo(target, *args, **kwargs)
        return _getaddrinfo(host, *args, **kwargs)

    socket.getaddrinfo = _aliased_getaddrinfo


# -- COA_KWDEFAULTS ---------------------------------------------------------------------------
_KWDEFAULTS: dict[str, list[tuple[str, str, object]]] = {}
for _item in filter(None, os.environ.get("COA_KWDEFAULTS", "").split(";")):
    try:
        _module, _qualname, _assign = _item.split(":", 2)
        _arg, _, _value = _assign.partition("=")
        _KWDEFAULTS.setdefault(_module, []).append((_qualname, _arg, json.loads(_value)))
    except ValueError:
        print(f"sitecustomize: COA_KWDEFAULTS entry ignored: {_item!r}", file=sys.stderr)


def _apply_kwdefaults(module) -> None:  # type: ignore[no-untyped-def]
    for qualname, arg, value in _KWDEFAULTS.get(module.__name__, []):
        fn = module
        for part in qualname.split("."):
            fn = getattr(fn, part, None)
        kw = getattr(fn, "__kwdefaults__", None)
        if not kw or arg not in kw:
            print(f"sitecustomize: {module.__name__}:{qualname} has no keyword-only {arg!r}; "
                  "COA_KWDEFAULTS entry ignored", file=sys.stderr)
            continue
        kw[arg] = value


class _KwDefaultsFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):  # type: ignore[no-untyped-def]
        if name not in _KWDEFAULTS:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is None or spec.loader is None:
            return spec
        exec_module = spec.loader.exec_module

        def _exec_and_patch(module):  # type: ignore[no-untyped-def]
            exec_module(module)
            _apply_kwdefaults(module)

        spec.loader.exec_module = _exec_and_patch  # type: ignore[method-assign]
        return spec


if _KWDEFAULTS:
    sys.meta_path.insert(0, _KwDefaultsFinder())


# -- COA_SOURCE_PATCHES -----------------------------------------------------------------------
_SOURCE_PATCHES: dict[str, list[tuple[str, str]]] = {}
_patch_names = [n for n in os.environ.get("COA_SOURCE_PATCHES", "").replace(";", ",").split(",") if n.strip()]
if _patch_names:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from source_patches import PATCHES  # noqa: E402

    for _name in _patch_names:
        if _name.strip() not in PATCHES:
            print(f"sitecustomize: COA_SOURCE_PATCHES: unknown patch {_name!r}", file=sys.stderr)
            continue
        for _module, _old, _new in PATCHES[_name.strip()]:
            _SOURCE_PATCHES.setdefault(_module, []).append((_old, _new))


class _PatchedSourceLoader(importlib.machinery.SourceFileLoader):
    def get_data(self, path):  # type: ignore[no-untyped-def]
        data = super().get_data(path)
        if not str(path).endswith(".py"):
            return data
        source = data.decode("utf-8")
        edits = _SOURCE_PATCHES[self.name]
        patched, missing = source, 0
        for old, new in edits:  # old: exact text (must appear once) or (regex, expected count)
            if isinstance(old, tuple):
                patched, n = re.subn(old[0], new, patched)
                missing += n != old[1]
            elif patched.count(old) == 1:
                patched = patched.replace(old, new)
            else:
                missing += 1
        if missing:
            print(f"sitecustomize: COA_SOURCE_PATCHES: {self.name} changed, loaded unpatched "
                  f"({missing} of {len(edits)} edits do not match)", file=sys.stderr)
            return data
        return patched.encode("utf-8")

    def path_stats(self, path):  # type: ignore[no-untyped-def]
        raise OSError  # no bytecode cache: always compile the patched source

    def set_data(self, path, data, *args):  # type: ignore[no-untyped-def]
        pass  # never write the patched bytecode next to the installed file


class _SourcePatchFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):  # type: ignore[no-untyped-def]
        if name not in _SOURCE_PATCHES:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is None or not spec.origin or not spec.origin.endswith(".py"):
            return spec
        spec.loader = _PatchedSourceLoader(name, spec.origin)
        return spec


if _SOURCE_PATCHES:
    sys.meta_path.insert(0, _SourcePatchFinder())
