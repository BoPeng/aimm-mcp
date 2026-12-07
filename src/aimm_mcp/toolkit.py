"""Registering tools whose arguments are known only at run time with the SDK's ``MCPServer``.

These are aimm-configure's ``TOOLS`` and the plugins' tools.

``MCPServer`` derives a tool's input schema from its function's signature, so ``tool_function``
builds a function with the signature of a list of ``Arg``: each argument with its type, its
description and whether it is required. The function gets the MCP ``Context`` and, for a tool
that asks the user first, the outcome of the question (``Resolve``), and calls ``run`` with the
arguments that were given.
"""

from __future__ import annotations

import inspect
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Awaitable, Callable, Dict, List, Mapping, Sequence

from mcp.server.mcpserver import Context, ElicitationResult, Resolve
from mcp_types import CallToolResult, TextContent
from pydantic import BaseModel, Field

__all__ = ["Arg", "Confirm", "result", "tool_function", "tool_name"]

_EMPTY = inspect.Parameter.empty


class Confirm(BaseModel):
    """What an elicitation asks: whether to go ahead."""

    confirm: bool = Field(default=True, title="Yes", description="Go ahead")


@dataclass
class Arg:
    """An argument of a tool."""

    name: str
    description: str
    type: Any = str
    required: bool = False
    default: Any = None


def tool_name(name: str) -> str:
    """A name MCP clients accept (``[A-Za-z0-9_-]``): ``ollama.list_models`` is ``ollama_list_models``."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def result(value: Mapping[str, Any], error: bool | None = None) -> CallToolResult:
    """A tool's result: the data as JSON text and as structured content.

    It is an error if ``error`` says so, or (by default) if the data has an ``error`` or is not
    ``ok`` (a draft aimm refused: the client fixes it).
    """
    data = dict(value)
    is_error = ("error" in data or data.get("ok") is False) if error is None else error
    text = json.dumps(data, indent=1, default=str, ensure_ascii=False)
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=json.loads(json.dumps(data, default=str)),
        is_error=is_error,
    )


def tool_function(
    name: str,
    args: Sequence[Arg],
    run: Callable[..., Awaitable[Any]],
    ask: Callable[..., Awaitable[Any]] | None = None,
) -> Callable[..., Awaitable[Any]]:
    """A function with the signature of ``args`` that calls ``run(ctx, given, answer)``.

    ``given`` are the arguments the client gave (those left out, or null, are not in it).
    ``ask``, if any, is called first as ``ask(ctx, given)``: it returns the question to ask
    the user (an ``Elicit`` of ``Confirm``), or None to ask nothing. The SDK asks it as the
    client's protocol version needs (an ``elicitation/create`` request, or an
    ``InputRequiredResult`` the client answers by calling again), and ``answer`` is the
    outcome: an ``ElicitationResult`` of ``Confirm``, or accepted with no data if nothing was
    asked.
    """
    params: List[inspect.Parameter] = []
    annotations: Dict[str, Any] = {}
    for arg in args:
        annotation: Any = Annotated[
            arg.type if arg.required else arg.type | None,  # type: ignore[operator]
            Field(description=arg.description),
        ]
        default = _EMPTY if arg.required else arg.default
        params.append(
            inspect.Parameter(
                arg.name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=annotation
            )
        )
        annotations[arg.name] = annotation
    params.append(inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context))
    annotations["ctx"] = Context
    names = [a.name for a in args]
    if ask is not None:
        answer: Any = Annotated[ElicitationResult[Confirm], Resolve(_asker(name, names, ask))]
        params.append(
            inspect.Parameter("answer", inspect.Parameter.KEYWORD_ONLY, annotation=answer)
        )
        annotations["answer"] = answer

    async def tool(**kwargs: Any) -> Any:
        given = {n: kwargs[n] for n in names if kwargs.get(n) is not None}
        return await run(kwargs["ctx"], given, kwargs.get("answer"))

    tool.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
    tool.__annotations__ = annotations
    tool.__name__ = name
    tool.__qualname__ = name
    return tool


def _asker(
    name: str, names: Sequence[str], ask: Callable[..., Awaitable[Any]]
) -> Callable[..., Awaitable[Any]]:
    """The resolver of a tool: ``ask(ctx, given)``, taking the tool's arguments by name."""
    params = [inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context)]
    params += [
        inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Any)
        for n in names
    ]

    async def asker(**kwargs: Any) -> Any:
        given = {n: kwargs[n] for n in names if kwargs.get(n) is not None}
        return await ask(kwargs["ctx"], given)

    asker.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
    asker.__annotations__ = {"ctx": Context, **dict.fromkeys(names, Any)}
    # the resolver's key in the protocol's request state
    asker.__name__ = asker.__qualname__ = f"ask_{name}"
    return asker
