from __future__ import annotations

from collections.abc import Callable
from typing import NotRequired, TypedDict, cast

from .exceptions import SamsungHealthError, UsageError
from .serialization import envelope, error_envelope

MAX_RECORD_LIMIT = 50


class PropertySchema(TypedDict, total=False):
    type: str
    description: str
    enum: list[str]
    minimum: int
    maximum: int
    minLength: int
    maxLength: int
    minItems: int
    maxItems: int
    uniqueItems: bool
    items: dict[str, str]
    default: bool


class InputSchema(TypedDict):
    type: str
    properties: dict[str, PropertySchema]
    additionalProperties: bool
    required: NotRequired[list[str]]


class ToolHints(TypedDict):
    readOnlyHint: bool
    destructiveHint: bool
    idempotentHint: bool
    openWorldHint: bool


class ToolInfo(TypedDict):
    name: str
    description: str
    inputSchema: InputSchema
    annotations: ToolHints


class ToolEntry(ToolInfo):
    handler: Callable[..., object]


class ToolContracts:
    def __init__(
        self,
        handlers: dict[str, Callable[..., object]],
        *,
        allow_records: bool,
        allow_sync: bool,
        refresh_enabled: bool,
    ) -> None:
        self._tools: dict[str, ToolEntry] = {}
        self._register_default_tools(handlers, allow_records, allow_sync, refresh_enabled)

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def list_tools(self) -> list[ToolInfo]:
        return [
            {
                "name": tool["name"],
                "description": tool["description"],
                "inputSchema": tool["inputSchema"],
                "annotations": tool["annotations"],
            }
            for tool in self._tools.values()
        ]

    def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        if not self.has_tool(name):
            return error_envelope("tool_not_found", f"unknown or disabled MCP tool: {name}")
        tool = self._tools[name]
        validation_error = _validate_arguments(tool["inputSchema"], arguments)
        if validation_error:
            return error_envelope("invalid_arguments", validation_error)
        try:
            return cast(dict[str, object], envelope(tool["handler"](**arguments)))
        except UsageError as exc:
            return error_envelope("invalid_arguments", str(exc))
        except SamsungHealthError as exc:
            return error_envelope("health_error", str(exc))
        except Exception:  # noqa: BLE001
            return error_envelope(
                "internal_error", "An internal error occurred during tool execution."
            )

    def _register_tool(
        self,
        name: str,
        description: str,
        input_schema: InputSchema,
        handler: Callable[..., object],
        *,
        read_only: bool = True,
        destructive: bool = False,
        idempotent: bool = True,
        open_world: bool = False,
    ) -> None:
        self._tools[name] = {
            "name": name,
            "description": description,
            "inputSchema": input_schema,
            "annotations": {
                "readOnlyHint": read_only,
                "destructiveHint": destructive,
                "idempotentHint": idempotent,
                "openWorldHint": open_world,
            },
            "handler": handler,
        }

    def _register_default_tools(
        self,
        handlers: dict[str, Callable[..., object]],
        allow_records: bool,
        allow_sync: bool,
        refresh_enabled: bool,
    ) -> None:
        # 1. status (strictly offline local inspection)
        self._register_tool(
            name="status",
            description="Inspect local authentication token presence and expiration timestamps without exposing secrets.",
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            handler=handlers["status"],
        )

        # 2. types
        self._register_tool(
            name="types",
            description="List supported Samsung Health manifest types and schema revision metadata.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional type name, alias, or substring filter",
                    }
                },
                "additionalProperties": False,
            },
            handler=handlers["types"],
        )

        # 3. inventory
        self._register_tool(
            name="inventory",
            description="Discover Samsung Health metric groups and searchable fields. Inspect definitions, local data availability, and record coverage.",
            input_schema={
                "type": "object",
                "properties": {
                    "manifest_id": {
                        "type": "string",
                        "description": "Optional manifest ID or alias to inspect",
                    },
                    "group": {
                        "type": "string",
                        "description": "List catalog types in a metric group",
                    },
                    "query": {
                        "type": "string",
                        "description": "Search schema field names and descriptions",
                    },
                    "field": {
                        "type": "string",
                        "description": "Exact field path; requires full manifest_id",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
            handler=handlers["inventory"],
        )

        # 4. analyze
        self._register_tool(
            name="analyze",
            description="Run structured analytics for sleep, daily activity, exercise, or generic types with formula provenance.",
            input_schema={
                "type": "object",
                "required": ["health_type"],
                "properties": {
                    "health_type": {
                        "type": "string",
                        "description": "Metric to analyze (e.g. sleep, activity, exercise, weight)",
                    },
                    "group_by": {
                        "type": "string",
                        "enum": ["day", "week", "month", "year"],
                        "description": "Calendar bucket size; requires field, since and until",
                    },
                    "field": {
                        "type": "string",
                        "description": "Measurement or categorical field listed by inventory",
                    },
                    "period": {
                        "type": "string",
                        "enum": ["day", "week", "month"],
                        "description": "Temporal aggregation period",
                    },
                    "latest": {
                        "type": "boolean",
                        "description": "Analyze the single latest relevant source record",
                    },
                    "since": {
                        "type": "string",
                        "description": "Start ISO-8601 timestamp or date",
                    },
                    "until": {
                        "type": "string",
                        "description": "End ISO-8601 timestamp or date",
                    },
                    "all_history": {
                        "type": "boolean",
                        "description": "Analyze entire historical local dataset",
                    },
                    "compare": {
                        "type": "string",
                        "enum": ["previous"],
                        "description": "Compare against preceding equivalent period",
                    },
                },
                "additionalProperties": False,
            },
            handler=handlers["analyze"],
        )

        # 5. summary
        self._register_tool(
            name="summary",
            description="Generate a unified multi-metric daily summary across steps, sleep, heart rate, and weight.",
            input_schema={
                "type": "object",
                "properties": {
                    "day": {
                        "type": "string",
                        "description": "Target date in YYYY-MM-DD format (defaults to current date)",
                    }
                },
                "additionalProperties": False,
            },
            handler=handlers["summary"],
        )

        # 6. sync_status
        self._register_tool(
            name="sync_status",
            description="Inspect cache status and per-stream timestamps of the latest successful sync. Set refresh=true to request a background refresh; acceptance does not mean it has completed.",
            input_schema={
                "type": "object",
                "properties": {"refresh": {"type": "boolean", "default": False}},
                "additionalProperties": False,
            },
            handler=handlers["sync_status"],
            read_only=not refresh_enabled,
            idempotent=not refresh_enabled,
            open_world=refresh_enabled,
        )

        # 7. read_records (sensitive / bounded / opt-in)
        if allow_records:
            self._register_tool(
                name="query",
                description="Run read-only SQL on any stored health stream. Find its JSON records table and available measurement tables with inventory(manifest_id). Use json_extract or json_each to query the data column.",
                input_schema={
                    "type": "object",
                    "required": ["sql", "tables", "since", "until"],
                    "properties": {
                        "sql": {"type": "string", "minLength": 1, "maxLength": 4096},
                        "tables": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 4,
                            "uniqueItems": True,
                        },
                        "since": {
                            "type": "string",
                            "description": "Start ISO-8601 date or timestamp",
                        },
                        "until": {
                            "type": "string",
                            "description": "End ISO-8601 date or timestamp; dates include the whole local day",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=handlers["query"],
            )
            self._register_tool(
                name="read_records",
                description="Retrieve bounded, privacy-redacted cached records; HRV intervals are decoded or null if invalid or oversized.",
                input_schema={
                    "type": "object",
                    "required": ["manifest_id"],
                    "properties": {
                        "manifest_id": {
                            "type": "string",
                            "description": "Target manifest ID or human alias",
                        },
                        "since": {
                            "type": "string",
                            "description": "Start ISO-8601 timestamp filter",
                        },
                        "until": {
                            "type": "string",
                            "description": "End ISO-8601 timestamp filter",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_RECORD_LIMIT,
                            "description": f"Maximum records to retrieve (clamped to {MAX_RECORD_LIMIT})",
                        },
                        "field": {
                            "type": "string",
                            "description": "Select one approved numeric measurement",
                        },
                        "fields": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 50,
                            "uniqueItems": True,
                            "description": "Select approved numeric measurements",
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": "Pagination offset",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=handlers["read_records"],
            )

        # 8. sync (opt-in)
        if allow_sync:
            self._register_tool(
                name="sync",
                description="Synchronize health records from Samsung Cloud into the local mirror database.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "manifest_id": {
                            "type": "string",
                            "description": "Specific manifest to synchronize (or omitted for core types)",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "Force sync ignoring cache freshness",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=handlers["sync"],
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=True,
            )

    # Tool implementations


def _validate_arguments(schema: InputSchema, arguments: object) -> str | None:
    """Validate the exact JSON subset used by MCP schemas without Python coercion."""
    if not isinstance(arguments, dict):
        return "arguments must be a JSON object"
    arguments = cast(dict[str, object], arguments)
    properties = schema.get("properties", {})
    unknown = set(arguments) - set(properties)
    if unknown:
        return f"unknown argument(s): {', '.join(sorted(unknown))}"
    missing = set(schema.get("required", [])) - set(arguments)
    if missing:
        return f"missing required argument(s): {', '.join(sorted(missing))}"
    for key, value in arguments.items():
        error = _validate_argument(key, value, properties[key])
        if error:
            return error
    return None


def _is_json_number(value: object, types: type | tuple[type, ...]) -> bool:
    return isinstance(value, types) and not isinstance(value, bool)


def _validate_argument(key: str, value: object, spec: PropertySchema) -> str | None:
    json_types: dict[str, Callable[[object], bool]] = {
        "string": lambda value: isinstance(value, str),
        "boolean": lambda value: isinstance(value, bool),
        "integer": lambda value: _is_json_number(value, int),
        "number": lambda value: _is_json_number(value, (int, float)),
        "object": lambda value: isinstance(value, dict),
        "array": lambda value: isinstance(value, list),
    }
    expected = spec.get("type")
    check = json_types.get(expected) if expected is not None else None
    if check is not None and not check(value):
        return f"argument {key} must have JSON type {expected}"
    if "enum" in spec and value not in spec["enum"]:
        return f"argument {key} is not an allowed value"
    if "minimum" in spec and cast(float, value) < spec["minimum"]:
        return f"argument {key} is below its minimum"
    if "maximum" in spec and cast(float, value) > spec["maximum"]:
        return f"argument {key} exceeds its maximum"
    return None
