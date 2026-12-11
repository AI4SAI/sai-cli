"""Offline operation discovery from the actual argparse command tree."""
from __future__ import annotations

import argparse
import re
from typing import Any

from . import __version__
from .errors import ConfigError


_CONNECTION = {"config", "profile", "base_url", "site", "cluster", "timeout", "cache", "no_cache", "allow_insecure_http"}


def _children(parser: argparse.ArgumentParser) -> dict[str, tuple[argparse.ArgumentParser, str]]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            summaries = {item.dest: item.help for item in action._choices_actions}
            return {name: (child, summaries[name]) for name, child in action.choices.items()}
    return {}


def _leaves(parser: argparse.ArgumentParser, path: tuple[str, ...] = (), summary: str = ""):
    children = _children(parser)
    if not children:
        yield path, summary, parser
    for name, (child, help_text) in children.items():
        yield from _leaves(child, (*path, name), help_text)


def _parameter(action: argparse.Action, *, default: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "name": action.dest, "flags": action.option_strings,
        "type": "boolean" if action.nargs == 0 else "integer" if action.type is int else "number" if action.type is float else "string",
        "arity": 1 if action.nargs is None else action.nargs,
        "required": action.required, "description": action.help or "",
    }
    if default != argparse.SUPPRESS:
        value["default"] = default
    if action.choices is not None:
        value["choices"] = list(action.choices)
    return value


def _parameters(parser: argparse.ArgumentParser, root: argparse.ArgumentParser, operation: dict) -> list[dict]:
    actions = {action.dest: action for action in root._actions if action.dest in _CONNECTION}
    actions.update({action.dest: action for action in parser._actions
                    if not isinstance(action, (argparse._HelpAction, argparse._VersionAction))})
    allowed = _CONNECTION - {"site", "cluster"} if operation["source"] not in {"native", "client"} else {"timeout"}
    if operation["site_option"]:
        allowed |= {"site"}
    if operation["cluster_option"]:
        allowed |= {"cluster"}
    if operation["source"] == "client":
        allowed = set()
    connection_options = parser.get_default("_connection_options")
    if connection_options is not None:
        allowed &= set(connection_options)
    return [_parameter(action, default=(root.get_default(name) if action.default == argparse.SUPPRESS else parser.get_default(name)))
            for name, action in actions.items() if name not in _CONNECTION or name in allowed]


def describe(root: argparse.ArgumentParser, path: list[str]) -> dict[str, Any]:
    selected, summary = root, ""
    for word in path:
        entry = _children(selected).get(word)
        if entry is None:
            raise ConfigError("Unknown command path; use sai describe to list operations.", code="command_not_found")
        selected, summary = entry
    detailed = not _children(selected)
    operations = []
    for words, help_text, parser in _leaves(selected, tuple(path), summary):
        metadata = parser.get_default("_operation")
        if metadata is None:
            raise RuntimeError("Command registration is missing operation metadata")
        operation = {"command": list(words), "summary": help_text,
                     **(metadata if detailed else {key: metadata[key] for key in ("source", "effect", "interaction")})}
        if detailed:
            operation["parameters"] = _parameters(parser, root, metadata)
            operation["exclusive_parameters"] = [
                {"parameters": [action.dest for action in group._group_actions], "required": group.required}
                for group in parser._mutually_exclusive_groups
            ]
        operations.append(operation)
    return {"schema_version": "cli.describe/v1", "client_version": __version__,
            "authorization_checked": False, "path": path, "detailed": detailed, "operations": operations}


def configure_help(root: argparse.ArgumentParser) -> None:
    """Present the same operation options in human help and discovery."""
    for _path, summary, parser in _leaves(root):
        operation = parser.get_default("_operation")
        allowed = {item["name"] for item in _parameters(parser, root, operation)}
        for action in parser._actions:
            if action.dest in _CONNECTION and action.dest not in allowed:
                action.help = argparse.SUPPRESS
        parser.description = summary
        if operation["site_required"]:
            parser.description += ". Choose --site from sai sites or use the configured site."


def render_description(value: dict) -> str:
    lines = []
    for operation in value["operations"]:
        lines.append(f"sai {' '.join(operation['command'])}  [{operation['effect']}; {operation['source']}]")
        lines.append("  " + operation["summary"])
        if operation.get("required_scopes"):
            lines.append("  Required scopes: " + ", ".join(operation["required_scopes"]))
        for condition in operation.get("conditional_requirements", []):
            if "effect" in condition:
                lines.append(f"  {condition['when']}: {condition['effect']}")
            if condition.get("scopes"):
                lines.append(f"  Additional scopes when {condition['when']}: " + ", ".join(condition["scopes"]))
        for parameter in operation.get("parameters", []):
            name = ", ".join(parameter["flags"]) or parameter["name"]
            lines.append(f"  {name}: {parameter['type']}" + (" (required)" if parameter["required"] else ""))
    return "\n".join(lines) + "\n"


def authorization_path(operation: dict, args: argparse.Namespace) -> list[str]:
    """Keep the argument that selects a separately authorized command form."""
    path = list(operation["command"])
    for condition in operation["conditional_requirements"]:
        name = condition.get("positional")
        value = getattr(args, name, None) if name else None
        if isinstance(value, str) and re.fullmatch(condition["pattern"], value):
            path.append(value)
    return path


def authorization_scopes(root: argparse.ArgumentParser, path: list[str]) -> tuple[str, ...]:
    """Use the installed operation declarations, including their readback."""
    scopes: set[str] = set()
    visited: set[tuple[str, ...]] = set()
    pending = [path]
    while pending:
        current = pending.pop()
        if tuple(current) in visited:
            continue
        visited.add(tuple(current))
        argument = None
        try:
            description = describe(root, current)
        except ConfigError:
            # A leaf may have an optional positional form with extra permissions.
            description = describe(root, current[:-1])
            if not description["detailed"] or not any(
                c.get("positional") and re.fullmatch(c["pattern"], current[-1])
                for c in description["operations"][0]["conditional_requirements"]
            ):
                raise
            argument = current[-1]
        if not description["detailed"]:
            pending.extend(item["command"] for item in description["operations"])
            continue
        operation = description["operations"][0]
        scopes.update(operation["required_scopes"])
        for condition in operation["conditional_requirements"]:
            if "positional" not in condition or argument is not None and re.fullmatch(condition["pattern"], argument):
                scopes.update(condition.get("scopes", ()))
        if operation["readback"]:
            pending.append(operation["readback"])
    if not scopes:
        raise ConfigError("This operation needs no additional Identity permission.")
    return tuple(sorted(scopes))
