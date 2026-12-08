"""Expose the same four local analysis operations to MCP clients over stdio."""

import json

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field

from finchvox.analysis_client import AnalysisClient, AnalysisClientError
from finchvox.analysis_types import CURSOR_PATTERN, MAX_PAGE_SIZE, QueryRequest
from finchvox.server_info import package_version
from finchvox.session import SAFE_SESSION_ID


class _SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(pattern=f"^{SAFE_SESSION_ID.pattern}$")


class _SpanPageRequest(_SessionRequest):
    limit: int = Field(50, ge=1, le=MAX_PAGE_SIZE)
    cursor: str | None = Field(None, pattern=CURSOR_PATTERN)


class _SpanRequest(_SessionRequest):
    span_id: str = Field(min_length=1, max_length=256)


def _tool(name: str, description: str, schema: dict) -> types.Tool:
    return types.Tool(
        name=name, description=description, input_schema=schema,
        annotations=types.ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )


_TOOLS = [
    _tool("get_catalog", "Discover LiveKit datasets, counting units, filters, examples, and index readiness.",
          {"type": "object", "properties": {}, "additionalProperties": False}),
    _tool("query", "Read rows or counts in a UTC window. Use get_catalog for field names and examples.",
          QueryRequest.model_json_schema()),
    _tool("list_spans", "Read a page of timing-only saved spans for one indexed session.",
          _SpanPageRequest.model_json_schema()),
    _tool("get_span", "Read one exact span and its replay link. Agent turns also include child timings.",
          _SpanRequest.model_json_schema()),
]


async def run_mcp(client: AnalysisClient) -> None:
    async def list_tools(_context, _params):
        return types.ListToolsResult(tools=_TOOLS)

    async def call_tool(_context, params: types.CallToolRequestParams):
        arguments = params.arguments or {}
        error = False
        try:
            match params.name:
                case "get_catalog":
                    payload = await client.get_catalog(**arguments)
                case "query":
                    payload = await client.query(arguments)
                case "list_spans":
                    payload = await client.list_spans(**arguments)
                case "get_span":
                    payload = await client.get_span(**arguments)
                case _:
                    raise AnalysisClientError(404, "Unknown analysis tool.")
        except AnalysisClientError as exc:
            error = True
            payload = exc.to_dict()
        except TypeError:
            error = True
            payload = {"status": 422, "detail": "Arguments must match the analysis tool schema."}
        return types.CallToolResult(
            is_error=error, structured_content=payload,
            content=[types.TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))],
        )

    server = Server(
        "finchvox-analysis", version=package_version(),
        instructions="Use get_catalog to discover the four local LiveKit analysis operations.",
        on_list_tools=list_tools, on_call_tool=call_tool,
    )
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
