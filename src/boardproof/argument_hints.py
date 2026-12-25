"""A short hint with an example call when a tool is called with a missing, unknown or wrong argument.

The MCP layer validates the arguments before the tool body runs, drops an argument the tool does not
have and answers a failure with pydantic's raw text. ``install`` does two things once, for every tool.

It makes every tool refuse an argument it does not have (issue 645: ``dryrun`` instead of ``dry_run``
wrote the file): at registration, lazily loaded toolsets included, the tool's argument model forbids
extra names and its input schema says so (``additionalProperties: false``). What a client sends beside
the arguments (``_meta`` with the progress token, ``task``, the retry fields) never reaches that model.

It wraps ``call_tool`` and rewrites the answer to a validation failure:

* a missing required field or an unknown argument: one short message that names the tool, each unknown
  argument with a close match and the known ones, and each missing field with what it is (the first
  line of its docstring ``Args`` entry, else its type), and shows one example call;
* any other validation failure (wrong type and so on): the raw message stays and the example is
  appended, and a key an object of the schema does not know is named with the known keys and a
  close match (``spec_check.unknown``, issue 638).

The wrapper of ``call_tool`` never validates, never changes the arguments and never turns a refusal into
an acceptance: it runs the original call and only changes the text of the error it raises. The example
is built from the tool's own input schema, so it cannot go stale; a test runs every registered
tool's example through that tool's own validation.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ConfigDict, ValidationError, create_model

from boardproof import spec_check

_MAX_DEPTH = 6


def _resolve(schema: Any, root: dict, seen: tuple[str, ...] = ()) -> Any:
    """Follow ``$ref`` chains inside the schema; a cycle or a dangling ref yields ``{}``."""
    while isinstance(schema, dict) and "$ref" in schema:
        ref = schema["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/") or ref in seen:
            return {}
        seen = seen + (ref,)
        node: Any = root
        for part in ref[2:].split("/"):
            node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return {}
        schema = node
    return schema if isinstance(schema, dict) else {}


def _value(schema: Any, root: dict, name: str, depth: int) -> Any:
    schema = _resolve(schema, root)
    if depth > _MAX_DEPTH:
        return None
    if "const" in schema:
        return schema["const"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    for key in ("anyOf", "oneOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            non_null = [o for o in options if _resolve(o, root).get("type") != "null"]
            return _value((non_null or options)[0], root, name, depth + 1)
    if isinstance(schema.get("allOf"), list) and schema["allOf"]:
        return _value(schema["allOf"][0], root, name, depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    if kind == "string":
        text = f"<{name}>"
        return text.ljust(int(schema.get("minLength") or 0), "x")
    if kind == "integer":
        low = schema.get("minimum")
        if low is None and schema.get("exclusiveMinimum") is not None:
            low = schema["exclusiveMinimum"] + 1
        return int(low) if low is not None else 1
    if kind == "number":
        low = schema.get("minimum")
        if low is None and schema.get("exclusiveMinimum") is not None:
            low = schema["exclusiveMinimum"] + 1
        return low if low is not None else 1
    if kind == "boolean":
        return False
    if kind == "array":
        if int(schema.get("minItems") or 0) >= 1:
            return [_value(schema.get("items", {}), root, name, depth + 1)] * int(schema["minItems"])
        return []
    if kind == "object":
        return example_arguments(schema, root, depth + 1) if schema.get("required") else {}
    return None


def example_arguments(schema: dict, root: dict | None = None, depth: int = 0) -> dict:
    """Placeholder values for the required fields of an input schema."""
    root = schema if root is None else root
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    out: dict[str, Any] = {}
    for name in schema.get("required") or []:
        out[name] = _value(props.get(name, {}), root, str(name), depth)
    return out


def _render(value: Any) -> str:
    if isinstance(value, (str, list, dict)) or value is None:
        try:
            return json.dumps(value)
        except (TypeError, ValueError):
            return "..."
    return repr(value)


def example_call(tool: str, schema: dict) -> str:
    """One example call, ``tool(name=value, ...)``, with the required fields only."""
    try:
        args = example_arguments(schema if isinstance(schema, dict) else {})
    except Exception:  # noqa: BLE001 - a hint must never raise
        args = {}
    return f"{tool}(" + ", ".join(f"{k}={_render(v)}" for k, v in args.items()) + ")"


def _docstring_args(fn: Any) -> dict[str, str]:
    """First line of each ``Args`` entry of the tool's docstring."""
    try:
        doc = inspect.getdoc(fn) or ""
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    in_args = False
    for line in doc.splitlines():
        stripped = line.strip()
        if not in_args:
            in_args = stripped in ("Args:", "Arguments:", "Parameters:")
            continue
        if line and not line[0].isspace():
            break
        if line.startswith("    ") and not line.startswith("     ") or (":" in stripped and line.startswith("  ") and not line.startswith("   ")):
            name, sep, rest = stripped.partition(":")
            name = name.split("(")[0].strip()
            if sep and name.isidentifier():
                out[name] = rest.strip()
    return out


def _type_text(schema: Any, root: dict) -> str:
    schema = _resolve(schema, root)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = " or ".join(str(k) for k in kind)
    if not kind:
        options = [o for key in ("anyOf", "oneOf") for o in schema.get(key, []) if isinstance(o, dict)]
        kind = " or ".join(dict.fromkeys(str(_resolve(o, root).get("type", "value")) for o in options)) or "value"
    return str(kind)


_MAX_DESCRIPTION = 100


def _short(line: str) -> str:
    """The line cut at a sentence end or a maximum length; empty when it would end mid-expression."""
    if len(line) > _MAX_DESCRIPTION:
        cut = line.rfind(". ", 0, _MAX_DESCRIPTION)
        line = line[: cut + 1] if cut > 0 else ""
    line = line.rstrip(".").strip()
    balanced = (
        line.count("`") % 2 == 0
        and line.count('"') % 2 == 0
        and all(line.count(o) == line.count(c) for o, c in ("()", "[]", "{}"))
    )
    return line if balanced else ""


def _describe(name: str, tool: Any) -> str:
    schema = tool.parameters if isinstance(getattr(tool, "parameters", None), dict) else {}
    prop = (schema.get("properties") or {}).get(name, {})
    resolved = _resolve(prop, schema)
    text = str(resolved.get("description") or prop.get("description") or "").strip()
    if not text:
        text = _docstring_args(getattr(tool, "fn", None)).get(name, "")
    first = _short(text.splitlines()[0].strip()) if text else ""
    return first or _type_text(prop, schema)


def _known_keys(schema: Any, loc: tuple, root: dict) -> list[str]:
    """The property names of the object that ``loc`` (a path of keys and list positions) lies in."""
    schema = _resolve(schema, root)
    for option in [o for key in ("anyOf", "oneOf", "allOf") for o in schema.get(key, []) if isinstance(o, dict)]:
        if known := _known_keys(option, loc, root):
            return known
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    if len(loc) == 1:
        return sorted(props)
    return _known_keys(schema.get("items") if isinstance(loc[0], int) else props.get(loc[0]), loc[1:], root)


def _unknown_keys(errors: list[Any], schema: dict) -> str:
    """One sentence per unknown key pydantic refused inside an object argument: where, the key, the known keys, a close
    match. The arguments of the call itself are ``_unknown_arguments``."""
    out = []
    for error in errors:
        loc = tuple(error["loc"])
        if len(loc) > 1 and error.get("type") == "extra_forbidden" and (known := _known_keys(schema, loc, schema)):
            where = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in loc[:-1]).lstrip(".")
            out.append(f"\n{where} has {spec_check.unknown({loc[-1]}, known)}")
    return "".join(out[:10])


def _unknown_arguments(errors: list[Any], schema: dict) -> str:
    """The sentence for every argument the tool does not have, or ""."""
    given = {e["loc"][0] for e in errors if e.get("type") == "extra_forbidden" and len(e["loc"]) == 1}
    props = schema.get("properties") or {}
    inside = {key: name for name in props for key in _known_keys(props[name], ("",), schema)}
    return spec_check.unknown_arguments(given, props, inside)


def _hint_message(name: str, tool: Any, exc: ValidationError) -> str:
    schema = tool.parameters if isinstance(getattr(tool, "parameters", None), dict) else {}
    example = example_call(name, schema)
    errors = exc.errors()
    missing = list(dict.fromkeys(str(e["loc"][0]) for e in errors if e.get("type") == "missing" and len(e["loc"]) == 1))
    unknown = _unknown_arguments(errors, schema)
    if all(len(e["loc"]) == 1 and e.get("type") in ("missing", "extra_forbidden") for e in errors):
        parts = [unknown] if unknown else []
        if missing:
            fields = ", ".join(f"`{field}` ({_describe(field, tool)})" for field in missing)
            parts.append(f"missing required field{'s' if len(missing) > 1 else ''} {fields}")
        ran = " The tool did not run." if unknown else ""
        return f"Error executing tool {name}: {'; '.join(parts)}.{ran} Example call: {example}"
    unknown = f"\n{unknown}" if unknown else ""
    return f"Error executing tool {name}: {exc}{unknown}{_unknown_keys(errors, schema)}\nExample call: {example}"


def _refuse_unknown_arguments(tool: Any) -> None:
    """Make one registered tool refuse an argument it does not have; the library reads the model on every call."""
    model = tool.fn_metadata.arg_model
    tool.fn_metadata.arg_model = create_model(model.__name__, __base__=model, __config__=ConfigDict(extra="forbid"))
    tool.parameters["additionalProperties"] = False


def install(mcp: Any) -> None:
    """Make every tool, present and future, refuse unknown arguments, and wrap ``mcp.call_tool`` so a
    validation failure carries the hint (once, for every tool)."""
    manager = mcp._tool_manager  # every registration goes through it; the library has no public hook
    register = manager.add_tool

    def add_tool(*args, **kwargs):
        tool = register(*args, **kwargs)
        _refuse_unknown_arguments(tool)
        return tool

    manager.add_tool = add_tool
    for tool in manager.list_tools():
        _refuse_unknown_arguments(tool)
    original = mcp.call_tool

    async def call_tool(name, arguments, *args, **kwargs):
        try:
            return await original(name, arguments, *args, **kwargs)
        except ToolError as exc:
            cause = exc.__cause__
            if not isinstance(cause, ValidationError) or type(exc) is not ToolError:
                raise
            try:
                tool = manager.get_tool(name)
                message = _hint_message(name, tool, cause) if tool is not None else None
            except Exception:  # noqa: BLE001 - a hint must never hide the original error
                message = None
            if message is None:
                raise
            raise ToolError(message) from cause

    mcp.call_tool = call_tool
