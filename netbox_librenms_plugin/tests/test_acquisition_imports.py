"""
Source acquisition and assessment run without a request, session or user.

The check reads the direct imports of acquisition/ and assessment/ only. A module they import,
such as librenms_api, can import django.core.cache. Acquisition reads cached identities through
its shared reader.
"""

import ast
import re
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
CHECKED = sorted([*(PACKAGE / "acquisition").glob("*.py"), *(PACKAGE / "assessment").glob("*.py")])
# The web adapter owns these: a background run has no request, no messages and no shared snapshot cache.
FORBIDDEN = (
    "django.core.cache",
    "django.contrib.messages",
    "django.contrib.sessions",
    "django.http",
    "django.shortcuts",
    "netbox_librenms_plugin.source_cache",
    "netbox_librenms_plugin.sync_cache",
    "netbox_librenms_plugin.views",
)


def _imported_modules(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def _forbidden(source, modules=FORBIDDEN):
    return sorted(
        {
            name
            for name in _imported_modules(source)
            if any(name == bad or name.startswith(f"{bad}.") for bad in modules)
        }
    )


@pytest.mark.parametrize("path", CHECKED, ids=lambda path: f"{path.parent.name}/{path.name}")
def test_acquisition_and_assessment_import_no_web_module(path):
    assert _forbidden(path.read_text()) == []


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ("from django.core.cache import cache", ["django.core.cache", "django.core.cache.cache"]),
        ("from django.contrib import messages", ["django.contrib.messages"]),
        ("from netbox_librenms_plugin import source_cache", ["netbox_librenms_plugin.source_cache"]),
        ("import netbox_librenms_plugin.views.mixins", ["netbox_librenms_plugin.views.mixins"]),
        ("from django.utils import timezone", []),
        ("from netbox_librenms_plugin.server_mappings import read_mapping", []),
    ],
)
def test_the_check_finds_a_web_import(source, found):
    assert _forbidden(source) == found


# The writer of the interface rows takes every value from the plan, so it reads no source of a decision.
APPLY_FORBIDDEN = (
    *FORBIDDEN,
    *(
        f"netbox_librenms_plugin.{module}"
        for module in ("interface_rules", "interface_state", "selection_draft", "sync_view_scope", "assessment.vlans")
    ),
)
# How the functions are named that decide an owner, a name, a type, a VLAN or a link.
RESOLVER_NAME = re.compile(r"^(resolve|plan|planned|synced|syncable|assess|load)_")


def _decisions(source):
    """Return what *source* uses to decide a value itself: a resolver, a request, or ``get_or_create``."""
    used = {node.name for node in _imported_names(source) if RESOLVER_NAME.match(node.name)}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in ("get_or_create", "update_or_create", "request"):
            used.add(node.attr)
        elif isinstance(node, ast.arg | ast.Name) and getattr(node, "arg", getattr(node, "id", "")) == "request":
            used.add("request")
    return sorted(used)


def _imported_names(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            yield from node.names


def test_the_interface_writer_takes_every_value_from_the_plan():
    source = (PACKAGE / "interface_apply.py").read_text()

    assert (_forbidden(source, APPLY_FORBIDDEN), _decisions(source)) == ([], [])


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ("from netbox_librenms_plugin.assessment.vlans import resolve_vlan", ["resolve_vlan"]),
        ("from netbox_librenms_plugin.interface_diff import planned_interface_type", ["planned_interface_type"]),
        ("interface, _new = owner.interfaces.get_or_create(name=name)", ["get_or_create"]),
        ("def apply_rows(rows, request): pass", ["request"]),
        ("from netbox_librenms_plugin.assessment.interfaces import link_writes, row_write", []),
    ],
)
def test_the_writer_check_finds_a_decision(source, found):
    assert _decisions(source) == found


def test_web_acquisition_uses_the_authorized_plan_adapter():
    """Web callers cannot bypass the adapter that checks source owners before HTTP."""
    forbidden = {
        "netbox_librenms_plugin.acquisition.coordinator.acquire",
        "netbox_librenms_plugin.acquisition.coordinator.plan_acquisition",
    }
    for path in (PACKAGE / "views").rglob("*.py"):
        imports = set(_imported_modules(path.read_text()))
        assert not imports & forbidden, str(path)
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "netbox_librenms_plugin.acquisition.coordinator" for alias in node.names), str(
                    path
                )
            if isinstance(node, ast.ImportFrom) and node.module == "netbox_librenms_plugin.acquisition":
                assert all(alias.name != "coordinator" for alias in node.names), str(path)
