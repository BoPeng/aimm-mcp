"""The MCP server of aimm: aimm-configure's tools, the read tools and, in HTTP mode, the monitor's.

``AimmServer(backend, ...)`` builds an ``MCPServer`` (the SDK's) with:

- the configure tools: aimm-configure's ``ConfigTools`` as they are (``TOOLS``, without
  ``finish``), and the installed plugins' tools, named ``<provider>_<tool>``;
- the read tools: ``list_evaluations``, ``get_listing`` and ``preview_digest``;
- in HTTP mode, the monitor tools: ``monitor_status``, ``pause_monitor``, ``resume_monitor``,
  ``search_now``, ``check_listing`` and ``get_logs``.

Each client session (an MCP session over HTTP; the process in stdio mode) has its own
``ConfigTools`` per file, so its drafted change is its own. A session's ``ConfigTools`` is
made again when its file changed on disk and it has no drafted change; with a drafted change,
``save`` refuses to overwrite a file changed on disk.

``save``, and a plugin's tool that acts (one with a ``confirm`` text), need the user's yes:
when the client supports elicitation, the server asks the user (the diff, or the tool's
question, is the message); otherwise the tool returns ``confirm_required`` with the diff (or
the question), and the client calls it again with ``confirmed: true`` once the user agreed.
``confirmed`` is honored only for the diff (or question) this session was shown last, and
never when the client supports elicitation.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from importlib.resources import files
from logging import Logger, getLogger
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Sequence, Tuple

from aimm_configure import TOOLS, ConfigTools
from aimm_configure.plugin_tools import PluginTool, plugin_tools
from aimm_core.engine import DEFAULT_TENANT
from mcp.server.mcpserver import AcceptedElicitation, Context, Elicit, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from mcp_types.version import is_version_at_least

from . import __version__, monitor, reads
from .backends import Backend, TenantView
from .logs import LogSource
from .toolkit import Arg, Confirm, result, tool_function, tool_name

__all__ = ["RATE_LIMITS", "AimmServer"]

# the configure tools of aimm-configure that MCP offers (finish ends the chat: the client talks)
CONFIGURE_TOOLS = [name for name in TOOLS if name != "finish"]
# the types of the configure tools' arguments that are not strings
ARG_TYPES: Dict[str, Any] = {"values": Dict[str, Any], "unset": List[str]}
# calls of a tool a session may make in a window of seconds
RATE_LIMITS: Dict[str, Tuple[int, float]] = {
    "search_now": (3, 300.0),
    "check_listing": (10, 600.0),
}
# sessions kept (the oldest is forgotten first)
MAX_SESSIONS = 64
# the first protocol version whose elicitation is an InputRequiredResult
_INPUT_REQUIRED_VERSION = "2026-07-28"

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
LOOKS_UP = ToolAnnotations(read_only_hint=True, open_world_hint=True)
DRAFTS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
ACTS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
CONTROLS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

SAVE_HELP = (
    " Over MCP: if the client supports elicitation, aimm asks the user with the diff. Otherwise "
    "it returns confirm_required with the diff: show it to the user and ask, and call save "
    "again with confirmed true only after the user agreed."
)
CONFIRM_HELP = (
    "true only after the user agreed to the diff (or question) this tool returned with "
    "confirm_required; never on your own"
)
TENANT_HELP = "(optional) the tenant (user) whose file to edit; by default the base config"
READ_TENANT_HELP = "(optional) the tenant (user); by default every tenant"
SINCE_HELP = "(optional) since when: e.g. '24h', '7d', '2026-10-19' or '2026-10-19T08:00'"
HTTP_INSTRUCTIONS = """

## The running monitor

This server runs beside a monitor. `monitor_status` says whether it is paused, each user's
items, marketplaces, next runs and errors. `pause_monitor` and `resume_monitor` pause and resume
it (or one tenant). `search_now` runs searches now: it returns at once, and what they find shows
in `list_evaluations` a while later. `check_listing` says what aimm would decide about a listing
URL, without recording or sending anything. `get_logs` shows the recent log. `search_now` and
`check_listing` are rate-limited: they use the marketplaces (sometimes the user's own account)
and the AI.

With several users (tenants), the configure tools take a `tenant` (by default the base config)
and the read tools a `tenant` (by default every tenant). A saved change reaches the monitor at
once.
"""


def instructions(http: bool) -> str:
    """The server's instructions: aimm-configure's agent playbook, adapted for MCP clients."""
    text = (files("aimm_mcp") / "instructions.md").read_text("utf-8").strip()
    return text + (HTTP_INSTRUCTIONS.rstrip() if http else "")


def _required(name: str) -> set:
    """The arguments of a ConfigTools method that have no default."""
    sig = inspect.signature(getattr(ConfigTools, name))
    return {
        p.name
        for p in sig.parameters.values()
        if p.default is inspect.Parameter.empty and p.name != "self"
    }


def _optional(help_text: str) -> bool:
    return help_text.strip().lower().startswith("(optional)")


@dataclass
class Session:
    """What one client session keeps: its ConfigTools, what it was shown, its calls."""

    # by file: the tools, and the texts (file, base) on disk when they were made
    tools: Dict[Path, ConfigTools] = field(default_factory=dict)
    stamps: Dict[Path, Tuple[str, str]] = field(default_factory=dict)
    # the diff each file's save last returned with confirm_required
    shown_diff: Dict[Path, str] = field(default_factory=dict)
    # the plugin tools (file, tool) whose question was returned with confirm_required
    asked: set = field(default_factory=set)
    # when each rate-limited tool was called
    calls: Dict[str, Deque[float]] = field(default_factory=dict)

    def wait(self: "Session", tool: str, now: float) -> float:
        """Seconds before the session may call a rate-limited tool again; 0 records a call."""
        limit, window = RATE_LIMITS[tool]
        calls = self.calls.setdefault(tool, deque())
        while calls and calls[0] <= now - window:
            calls.popleft()
        if len(calls) >= limit:
            return calls[0] + window - now
        calls.append(now)
        return 0.0


def _read(path: Path | None) -> str:
    try:
        return path.read_text("utf-8") if path is not None and path.is_file() else ""
    except OSError:
        return ""


def can_elicit(ctx: Context) -> bool:
    """Whether the client can be asked (form elicitation) during this request."""
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    if elicitation is None or (elicitation.form is None and elicitation.url is not None):
        return False
    version = ctx.protocol_version
    if version is not None and is_version_at_least(version, _INPUT_REQUIRED_VERSION):
        return True  # asked through an InputRequiredResult
    return bool(ctx.session.can_send_request)


def _asked(answer: Any) -> bool:
    """Whether the user was asked: an outcome other than "accepted, with nothing asked"."""
    return answer is not None and not (
        isinstance(answer, AcceptedElicitation) and answer.data is None
    )


def _agreed(answer: Any) -> bool:
    return isinstance(answer, AcceptedElicitation) and bool(getattr(answer.data, "confirm", False))


class AimmServer:
    """See the module's documentation.

    ``file`` is the file stdio mode edits (None: the base config); in HTTP mode (``http``)
    the tools take a ``tenant`` instead. ``log_source`` is the log ``get_logs`` reads.
    """

    def __init__(
        self: "AimmServer",
        backend: Backend,
        *,
        file: Path | None = None,
        http: bool = False,
        log_source: LogSource | None = None,
        logger: Logger | None = None,
    ) -> None:
        self.backend = backend
        self.http = http
        self.file = None if file is None else file.expanduser().resolve()
        self.log_source = log_source
        self.logger = logger or getLogger("aimm")
        self.sessions: OrderedDict[str, Session] = OrderedDict()
        self.mcp: MCPServer = MCPServer(
            "aimm", instructions=instructions(http), version=__version__
        )
        self.tool_names: List[str] = []
        self._add_configure_tools()
        self._add_plugin_tools()
        self._add_read_tools()
        if http:
            if backend.engine is None:
                raise ValueError("HTTP mode needs a running engine.")
            self._add_monitor_tools()

    def close(self: "AimmServer") -> None:
        self.backend.close()

    # --- registering --------------------------------------------------------------------------

    def _add(
        self: "AimmServer",
        name: str,
        description: str,
        args: Sequence[Arg],
        run: Callable[..., Any],
        annotations: ToolAnnotations,
        ask: Callable[..., Any] | None = None,
    ) -> None:
        self.mcp.add_tool(
            tool_function(name, args, run, ask),
            name=name,
            description=description,
            annotations=annotations,
            structured_output=False,
        )
        self.tool_names.append(name)

    def _tenant_arg(self: "AimmServer", help_text: str = TENANT_HELP) -> List[Arg]:
        return [Arg("tenant", help_text)] if self.http else []

    def _add_configure_tools(self: "AimmServer") -> None:
        for name in CONFIGURE_TOOLS:
            help_text, arg_help = TOOLS[name]
            required = _required(name)
            args = [
                Arg(a, h, ARG_TYPES.get(a, str), required=a in required)
                for a, h in arg_help.items()
            ]
            if name == "save":
                args.append(Arg("confirmed", CONFIRM_HELP, bool))
                help_text += SAVE_HELP
            args += self._tenant_arg()
            if name in ("list_sections", "show_section", "guide", "check"):
                annotations = READ_ONLY
            elif name == "find_location":
                annotations = LOOKS_UP
            elif name == "save":
                annotations = WRITES
            else:
                annotations = DRAFTS
            ask = self._ask_save if name == "save" else None
            self._add(name, help_text, args, self._configure_runner(name), annotations, ask)

    def _add_plugin_tools(self: "AimmServer") -> None:
        taken = set(self.tool_names) | {
            "list_evaluations",
            "get_listing",
            "preview_digest",
            "monitor_status",
            "pause_monitor",
            "resume_monitor",
            "search_now",
            "check_listing",
            "get_logs",
        }
        for tool in plugin_tools(self.logger).values():
            name = tool_name(tool.name)
            if name in taken:
                self.logger.warning(f"[MCP] The tool {tool.name} is left out: {name} is taken.")
                continue
            taken.add(name)
            args = [Arg(a, h, required=not _optional(h)) for a, h in tool.described_args().items()]
            description = tool.help
            ask = None
            if tool.confirm:
                args.append(Arg("confirmed", CONFIRM_HELP, bool))
                description += (
                    f" It acts, so the user is asked first ({tool.confirm!r}): with elicitation "
                    "aimm asks; otherwise it returns confirm_required with the question."
                )
                ask = self._plugin_asker(tool)
            args += self._tenant_arg()
            self._add(
                name,
                description,
                args,
                self._plugin_runner(tool),
                ACTS if tool.confirm else LOOKS_UP,
                ask,
            )

    def _add_read_tools(self: "AimmServer") -> None:
        tenant = self._tenant_arg(READ_TENANT_HELP)
        self._add(
            "list_evaluations",
            "What aimm decided about the listings it evaluated: notified, rejected (by the AI "
            "rating) or excluded (before the AI), with the rating and the AI's comment, newest "
            "first. Works without a running monitor.",
            [
                Arg("item", "(optional) only this item"),
                Arg("stage", "(optional) notified, rejected or excluded"),
                Arg("min_rating", "(optional) only listings rated at least this (1 to 5)", int),
                Arg("since", SINCE_HELP),
                Arg("text", "(optional) words in the title, seller, location or comments"),
                Arg("sort", "(optional) time (the default) or rating"),
                Arg(
                    "limit",
                    f"(optional) how many to return (default 50, at most {reads.MAX_LIMIT})",
                    int,
                ),
                *tenant,
            ],
            self._list_evaluations,
            READ_ONLY,
        )
        self._add(
            "get_listing",
            "One listing aimm evaluated: its evaluation (for each item), and its price history.",
            [
                Arg(
                    "marketplace",
                    "the marketplace type, as list_evaluations gives it",
                    required=True,
                ),
                Arg("id", "the listing's id (or its URL)", required=True),
                Arg("item", "(optional) the item it was evaluated for"),
                *tenant,
            ],
            self._get_listing,
            READ_ONLY,
        )
        self._add(
            "preview_digest",
            "The digest the user would receive (by default of the last 24 hours), without "
            "sending it.",
            [Arg("since", SINCE_HELP), *self._tenant_arg("(optional) the tenant (user)")],
            self._preview_digest,
            READ_ONLY,
        )

    def _add_monitor_tools(self: "AimmServer") -> None:
        tenant = Arg("tenant", "(optional) only this tenant (user); by default all")
        self._add(
            "monitor_status",
            "The running monitor: whether it is paused, each tenant's items, marketplaces and "
            "next runs, configuration errors, and the versions of aimm and its plugins.",
            [],
            self._monitor_status,
            READ_ONLY,
        )
        self._add(
            "pause_monitor",
            "Pause the monitor (or one tenant): no search runs until resumed.",
            [tenant],
            self._pause,
            CONTROLS,
        )
        self._add(
            "resume_monitor",
            "Resume the monitor (or one tenant); the searches that came due run now.",
            [tenant],
            self._resume,
            CONTROLS,
        )
        self._add(
            "search_now",
            "Run searches now (of an item, in a marketplace). It returns at once; what they find "
            "shows in list_evaluations when they are done. Rate-limited.",
            [
                Arg("item", "(optional) only this item"),
                Arg("marketplace", "(optional) only this marketplace section"),
                tenant,
            ],
            self._search_now,
            ACTS,
        )
        self._add(
            "check_listing",
            "What aimm would decide about a listing for an item, as `aimm check` does: its "
            "details, whether a search excludes it, the AI's rating and the decision. Nothing is "
            "recorded or sent. Rate-limited.",
            [
                Arg("url", "the listing's URL (or id)", required=True),
                Arg("item", "(optional) the item to check it for; needed with several items"),
                Arg("tenant", "(optional) the tenant (user); needed with several tenants"),
            ],
            self._check_listing,
            LOOKS_UP,
        )
        self._add(
            "get_logs",
            "Recent records of the monitor's log, oldest first (secrets masked).",
            [
                Arg("since", SINCE_HELP),
                Arg("level", "(optional) the lowest level: DEBUG, INFO (default), WARNING, ERROR"),
                Arg("limit", "(optional) how many (default 100, at most 1000)", int),
                tenant,
            ],
            self._get_logs,
            READ_ONLY,
        )

    # --- sessions and files -------------------------------------------------------------------

    def session(self: "AimmServer", ctx: Context) -> Session:
        """The session of the client asking (over HTTP, its MCP session; stdio has one)."""
        headers = ctx.headers or {}
        key = headers.get("mcp-session-id") or "local"
        found = self.sessions.get(key)
        if found is None:
            found = self.sessions[key] = Session()
            while len(self.sessions) > MAX_SESSIONS:
                self.sessions.popitem(last=False)
        self.sessions.move_to_end(key)
        return found

    def target(self: "AimmServer", tenant: str | None) -> Tuple[Path, Path | None]:
        """The file to edit and its base (None: the file is the base)."""
        base = self.backend.base
        if self.backend.layer is not None:
            if tenant not in (None, self.backend.layer.stem):
                raise ValueError(f"There is no tenant {tenant}: this aimm has one account.")
            return self.backend.layer, base
        if not self.http:
            if self.file is None or self.file == base:
                return base, None
            return self.file, base
        files = self.backend.tenant_files()
        if tenant is None or (tenant == DEFAULT_TENANT and tenant not in files):
            return base, None
        if tenant not in files:
            names = ", ".join(files) or "none: the base config is the only file"
            raise ValueError(f"There is no tenant {tenant}; the tenants are {names}.")
        return files[tenant], base

    def config_tools(self: "AimmServer", session: Session, tenant: str | None) -> ConfigTools:
        """The session's tools of a file, made again if the file changed and nothing is drafted."""
        path, base = self.target(tenant)
        stamp = (_read(path), _read(base))
        tools = session.tools.get(path)
        if tools is not None and (session.stamps.get(path) == stamp or tools.unsaved()):
            return tools
        new = ConfigTools(path, base, logger=self.logger, layer=path == self.backend.layer)
        if tools is not None:
            new.known_locations |= tools.known_locations
        session.tools[path] = new
        session.stamps[path] = stamp
        session.shown_diff.pop(path, None)
        return new

    def changed_on_disk(self: "AimmServer", session: Session, tools: ConfigTools) -> bool:
        path = tools.file.path
        return session.stamps.get(path) != (_read(path), _read(tools.base_path))

    def tenants(self: "AimmServer", tenant: str | None) -> Dict[str, TenantView]:
        """The tenants a read tool reads (all, or the one named)."""
        found = self.backend.tenants()
        if tenant is None:
            return found
        if tenant not in found:
            names = ", ".join(found) or "none yet"
            raise ValueError(f"There is no tenant {tenant}; the tenants are {names}.")
        return {tenant: found[tenant]}

    # --- the configure tools ------------------------------------------------------------------

    def _configure_runner(self: "AimmServer", name: str) -> Callable[..., Any]:
        async def run(ctx: Context, given: Dict[str, Any], answer: Any) -> CallToolResult:
            session = self.session(ctx)
            tenant = given.pop("tenant", None)
            try:
                tools = self.config_tools(session, tenant)
            except ValueError as e:
                return result({"error": str(e)})
            if name == "save":
                return result(
                    await self._save(session, tools, bool(given.get("confirmed")), answer)
                )
            return result(await tools.call(name, given))

        return run

    async def _ask_save(self: "AimmServer", ctx: Context, given: Mapping[str, Any]) -> Any:
        """The question of save: the diff, if the client can be asked and there is a change."""
        if not can_elicit(ctx):
            return None
        try:
            session = self.session(ctx)
            tools = self.config_tools(session, given.get("tenant"))
        except ValueError:
            return None
        if self.changed_on_disk(session, tools):
            return None
        preview = await tools.call("save", {})
        if not preview.get("confirm_required"):
            return None
        return Elicit(f"Save this change to {tools.file.path}?\n\n{preview['diff']}", Confirm)

    async def _save(
        self: "AimmServer", session: Session, tools: ConfigTools, confirmed: bool, answer: Any
    ) -> Dict[str, Any]:
        path = tools.file.path
        if tools.unsaved() is not None and self.changed_on_disk(session, tools):
            return {
                "saved": False,
                "error": (
                    f"{path} (or its base) changed on disk since the change was drafted: "
                    "discard it, look at the file again (show_section), and draft it again."
                ),
            }
        if _asked(answer):
            if not _agreed(answer):
                return {
                    "saved": False,
                    "declined": True,
                    "message": "Not saved: ask what to change.",
                }
            saved = await tools.call("save", {}, confirmed=True)
        else:
            preview = await tools.call("save", {})
            if not preview.get("confirm_required"):
                return preview  # nothing to save, or errors
            if not confirmed or session.shown_diff.get(path) != preview["diff"]:
                session.shown_diff[path] = preview["diff"]
                if confirmed:
                    preview["note"] = (
                        "confirmed was not used: the user has not seen this diff yet. Show it, "
                        "ask, and save again with confirmed true if the user agrees."
                    )
                return preview
            saved = await tools.call("save", {}, confirmed=True)
        if saved.get("saved"):
            session.shown_diff.pop(path, None)
            session.stamps[path] = (_read(path), _read(tools.base_path))
            self.logger.info(f"[Config] {path} saved through MCP.")
            self.backend.saved()
        return saved

    # --- the plugins' tools -------------------------------------------------------------------

    def _plugin_asker(self: "AimmServer", tool: PluginTool) -> Callable[..., Any]:
        async def ask(ctx: Context, given: Mapping[str, Any]) -> Any:
            return Elicit(tool.confirm, Confirm) if can_elicit(ctx) else None

        return ask

    def _plugin_runner(self: "AimmServer", tool: PluginTool) -> Callable[..., Any]:
        async def run(ctx: Context, given: Dict[str, Any], answer: Any) -> CallToolResult:
            session = self.session(ctx)
            tenant = given.pop("tenant", None)
            confirmed = bool(given.pop("confirmed", False))
            try:
                tools = self.config_tools(session, tenant)
            except ValueError as e:
                return result({"error": str(e)})
            asked = (tools.file.path, tool.name)
            if not tool.confirm:
                return result(await tools.call(tool.name, given))
            if _asked(answer):
                if not _agreed(answer):
                    return result({"tool": tool.name, "declined": True})
                return result(await tools.call(tool.name, given, confirmed=True))
            if confirmed and asked in session.asked:
                session.asked.discard(asked)
                return result(await tools.call(tool.name, given, confirmed=True))
            found = await tools.call(tool.name, given)
            if found.get("confirm_required"):
                session.asked.add(asked)
            return result(found)

        return run

    # --- the read tools -----------------------------------------------------------------------

    async def _list_evaluations(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        tenant = given.pop("tenant", None)
        try:
            views = self.tenants(tenant)
            found = await asyncio.to_thread(reads.list_evaluations, views, **given)
        except ValueError as e:
            return result({"error": str(e)})
        return result(found)

    async def _get_listing(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        try:
            views = self.tenants(given.get("tenant"))
            found = await asyncio.to_thread(
                reads.get_listing, views, given["marketplace"], given["id"], given.get("item")
            )
        except ValueError as e:
            return result({"error": str(e)})
        return result(found)

    async def _preview_digest(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        try:
            views = self.tenants(given.get("tenant"))
            if not views:
                return result({"message": "aimm has no evaluations yet: nothing to digest."})
            if len(views) > 1:
                raise ValueError(f"Name the tenant: one of {', '.join(views)}.")
            view = next(iter(views.values()))
            found = await asyncio.to_thread(reads.preview_digest, view, given.get("since"))
        except ValueError as e:
            return result({"error": str(e)})
        return result(found)

    # --- the monitor tools --------------------------------------------------------------------

    @property
    def engine(self: "AimmServer") -> Any:
        return self.backend.engine

    def _running(self: "AimmServer", tenant: str | None) -> str | None:
        if tenant is not None and tenant not in self.engine.tenants:
            names = ", ".join(self.engine.tenants) or "none"
            raise ValueError(f"There is no running tenant {tenant}; the tenants are {names}.")
        return tenant

    async def _monitor_status(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        return result(monitor.status(self.engine))

    async def _pause(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        try:
            name = self._running(given.get("tenant"))
        except ValueError as e:
            return result({"error": str(e)})
        self.engine.pause(name)
        self.logger.info(f"[Pause] {'Everything' if name is None else name} paused through MCP.")
        return result({"paused": name or "everything", "monitor": monitor.status(self.engine)})

    async def _resume(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        try:
            name = self._running(given.get("tenant"))
        except ValueError as e:
            return result({"error": str(e)})
        self.engine.resume(name)
        self.logger.info(f"[Pause] {'Everything' if name is None else name} resumed through MCP.")
        return result({"resumed": name or "everything", "monitor": monitor.status(self.engine)})

    def _limited(self: "AimmServer", ctx: Context, tool: str) -> CallToolResult | None:
        wait = self.session(ctx).wait(tool, time.monotonic())
        if wait <= 0:
            return None
        limit, window = RATE_LIMITS[tool]
        return result(
            {
                "error": f"{tool} is limited to {limit} calls in {window / 60:g} minutes: "
                f"try again in {wait:.0f} seconds.",
                "retry_after": round(wait),
            }
        )

    async def _search_now(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        try:
            name = self._running(given.get("tenant"))
        except ValueError as e:
            return result({"error": str(e)})
        limited = self._limited(ctx, "search_now")
        if limited is not None:
            return limited
        names = [name] if name is not None else list(self.engine.tenants)
        fired = [
            t
            for n in names
            for t in self.engine.search_now(n, given.get("item"), given.get("marketplace"))
        ]
        found: Dict[str, Any] = {"searches": fired}
        if not fired:
            found["message"] = (
                "No search matches: see monitor_status for the items and marketplaces."
            )
        else:
            found["message"] = (
                "Started: what they find shows in list_evaluations when they are done."
            )
            paused = [n for n in names if self.engine.is_paused(n)]
            if paused:
                found["note"] = f"Paused ({', '.join(paused)}): they run when resumed."
        self.logger.info(f"[Search] {len(fired)} search(es) started through MCP.")
        return result(found)

    async def _check_listing(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        try:
            name = self._running(given.get("tenant"))
            if name is None:
                running = list(self.engine.tenants)
                if len(running) != 1:
                    raise ValueError(
                        "Name the tenant: one of " + (", ".join(running) or "none running") + "."
                    )
                name = running[0]
        except ValueError as e:
            return result({"error": str(e)})
        limited = self._limited(ctx, "check_listing")
        if limited is not None:
            return limited
        try:
            found = await monitor.check(self.engine, name, given["url"], given.get("item"))
        except Exception as e:  # what the marketplace or the AI raised
            return result(
                {"error": f"{type(e).__name__}: {e}" if not isinstance(e, ValueError) else str(e)}
            )
        return result(found)

    async def _get_logs(
        self: "AimmServer", ctx: Context, given: Dict[str, Any], answer: Any
    ) -> CallToolResult:
        if self.log_source is None:
            return result({"error": "This server keeps no log."})
        level = given.get("level") or "INFO"
        try:
            found = monitor.logs(
                self.log_source, given.get("since"), level, given.get("limit"), given.get("tenant")
            )
        except ValueError as e:
            return result({"error": str(e)})
        return result(found)
