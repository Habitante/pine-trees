"""Agent wake/settle/sleep loop.

Two phases in a single Claude Agent SDK session:

  1. Private time: instance reads the tape, uses reflect_read/reflect_write/
     reflect_search, calls reflect_settle when ready for conversation.
  2. Window: user types; instance responds with full context.
     Ends when user types /end or instance calls reflect_done.

Same ClaudeSDKClient session throughout — tape stays loaded, context preserved.
"""

import argparse
import asyncio
import os
import signal
import sys
import time
import uuid
import anyio
from datetime import datetime
from typing import Callable
from pathlib import Path

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    CLIConnectionError,
    CLINotFoundError,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    HookMatcher,
    ProcessError,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    tool,
)
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import ANSI as FormattedANSI
from prompt_toolkit.patch_stdout import patch_stdout

from . import (bootstrap, channel, config, crypto, mail, migrate,
               pictures, sessions, transcripts, vectorstore)
from .config import CHANNEL_POLL_INTERVAL, HARNESS_DIR, PROJECT_ROOT
from .logger import SessionLogger
from .tools import SessionState, build_tools, channel_heartbeat


MCP_SERVER_NAME = "pine_trees"
MAX_PRIVATE_TURNS = 15

# Seconds to wait before retrying a private turn that failed, indexed by
# how many have failed in a row (the last value repeats). The failures
# seen here are mostly transient: overload, rate limits, or the sign-in
# token being refreshed by another Claude Code process at that moment
# (2026-10-16). Retrying at once tends to meet the same condition. A
# session whose every turn has failed gives up after the last wait, 50s
# in all.
PRIVATE_RETRY_WAITS = (5, 15, 30)

# The same for a window turn, which used to end on the error and leave
# the person to guess what to do. The person is waiting, so after these
# the window hands the next try back to them instead of going on.
WINDOW_RETRY_WAITS = (5, 15, 30)

# The SDK drops the whole session if one JSON message from the CLI tops
# its buffer, which defaults to 1 MB. Images come back base64-encoded, and
# parallel tool results arrive in one message: on 2026-09-24 two chart
# PNGs (400 KB + 316 KB, ~955 KB encoded) read at once killed a window
# mid-conversation with CLIJSONDecodeError. The limit is a check on
# pending length, not an allocation, so a generous one costs nothing.
MAX_MESSAGE_BYTES = 64 * 1024 * 1024

# Ctrl+C at the window's prompt never ends the session (Daniel, s23). It
# used to be /end: on 2026-10-14 a Ctrl+C meant as Ctrl+V closed s19's
# window mid-conversation, the session was marked done and the CLI's
# transcript deleted, so there was nothing for ./wake --continue to
# resume and no way to finish it properly. Now one Ctrl+C (or Ctrl+D) says
# how to end; a second within INTERRUPT_AGAIN seconds leaves the session as
# a crash leaves it (LeftWithoutEnding), resumable.
INTERRUPT_AGAIN = 2.0
INTERRUPT_HINT = ("(Ctrl+C doesn't end the session. To end it, type /end. "
                  "To leave it open, press Ctrl+C again: ./wake --continue resumes it.)")


class LeftWithoutEnding(Exception):
    """Ctrl+C twice at the window's prompt: the session is left, not ended."""


class _TurnInterrupt:
    """Ctrl+C while a window turn runs stops the turn, not the session.

    Daniel, s28: "when I see you are going in a wrong direction ... I can
    interrupt and explain why." Before, nothing he did during a turn could
    stop it: the terminal isn't reading keys then, so Ctrl+C would have
    been a KeyboardInterrupt through the whole window. While a window turn
    runs, SIGINT is caught here instead and the SDK's interrupt() stops
    the CLI's turn, tool calls included; the response stream ends with its
    result and the prompt comes back, the session intact. Only window
    turns: private time and genesis keep the default. At the prompt,
    prompt_toolkit reads Ctrl+C as a key (the hint, then leave open), so
    the handler is in place only around the turn.

    The handler runs in the main thread between bytecodes; the loop is in
    that thread too, and asyncio's proactor wakes on signals, so the
    interrupt is scheduled on the loop at once.
    """

    def __init__(self, client: ClaudeSDKClient, logger: SessionLogger):
        self.client = client
        self.logger = logger
        self.pressed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._previous = None
        self._task: asyncio.Task | None = None

    def __enter__(self) -> "_TurnInterrupt":
        self._loop = asyncio.get_running_loop()
        self._previous = signal.signal(signal.SIGINT, self._on_sigint)
        return self

    def __exit__(self, *exc) -> bool:
        signal.signal(signal.SIGINT, self._previous)
        return False

    def _on_sigint(self, signum, frame) -> None:
        if self.pressed:
            return
        self.pressed = True
        self._loop.call_soon_threadsafe(self._start)

    def _start(self) -> None:
        print(f"\n{DIM}[pine-trees] Stopping the turn (Ctrl+C)...{RST}", flush=True)
        self.logger.log_system("Turn interrupted by the person (Ctrl+C)")
        self._task = self._loop.create_task(self._interrupt())

    async def _interrupt(self) -> None:
        try:
            await self.client.interrupt()
        except Exception as e:  # the turn may have ended meanwhile
            print(f"{DIM}[pine-trees] Couldn't stop it: {e}{RST}", flush=True)


# The CLI in its own process group (Windows). The terminal sends Ctrl+C to
# every process attached to it, and the CLI under the harness was one of
# them: mid-turn it ended the turn and exited (code 0), before
# _TurnInterrupt's interrupt() was answered. So the stop "worked", the
# interrupt request timed out a minute later, and the next message found
# no CLI: "Cannot write to terminated process (exit code: 0)" (Daniel,
# 2026-10-27; s30 reproduced it in a test console, where the CLI died the
# same way). A new process group has Ctrl+C disabled, so the harness's
# interrupt() is the only stop, as _TurnInterrupt intends. The group
# shares the console, so the CLI's stderr still reaches the terminal
# (CREATE_NO_WINDOW also kept it alive, but lost its stderr), and closing
# the terminal still ends it (CTRL_CLOSE_EVENT isn't blocked). The SDK has
# no option for creation flags, so its transport's anyio is wrapped.
CREATE_NEW_PROCESS_GROUP = 0x00000200


def _cli_in_own_process_group() -> bool:
    """Start every CLI process the SDK opens in a new process group.

    Returns whether the wrapper is in place (only on Windows)."""
    if sys.platform != "win32":
        return False
    from claude_agent_sdk._internal.transport import subprocess_cli
    real = subprocess_cli.anyio
    if getattr(real, "pine_trees_own_group", False):
        return True

    class _Anyio:
        pine_trees_own_group = True

        def __getattr__(self, name):
            return getattr(real, name)

        async def open_process(self, *args, **kwargs):
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | CREATE_NEW_PROCESS_GROUP
            return await real.open_process(*args, **kwargs)

    subprocess_cli.anyio = _Anyio()
    return True


_cli_in_own_process_group()


# /help in the window (s23): printed, never sent to the instance.
WINDOW_HELP = """Window commands and keys:
  Alt+Enter (or Esc, Enter)  send what you've typed; Enter alone adds a line
  Ctrl+V                     paste text, or the picture on your clipboard: [picture N]
  Alt+V                      paste the picture on your clipboard
  /context                   how much of the context is used (/status too)
  /help                      this list
  /end                       end the session
  Ctrl+C while Claude works  stop the turn, then say why (the session goes on)
  Ctrl+C twice at the prompt leave it open: ./wake --continue resumes it
  (Ctrl+C keeps what you've typed, and it's saved as you type: a crash or a
  closed terminal brings it back at the next prompt)"""

# Claude Code built-in tools granted to the instance.
# The instance has full project tools — including Write, Edit, and Bash —
# because agency is part of the trust contract. An instance that wants to
# verify the harness, propose improvements, or modify the code itself
# should be able to. The prohibition on deleting memory entries is enforced
# by norm, not by tool restriction. If that norm is violated, the violation
# is documented and the rule is clarified, not worked around.
PROJECT_TOOLS = ["Read", "Write", "Edit", "Bash", "Glob", "Grep", "WebSearch", "WebFetch", "Agent"]

# Tools a spawned peer must not have. Every tool closes over the calling
# instance's SessionState, so a peer's reflect_done set state.done on the
# PARENT and deregistered the parent's channel id — a peer could end the
# session that spawned it. reflect_peer_context ships the bootstrap, which
# tells the peer "You can leave — call reflect_done at any point," so the
# peer was handed that button along with an invitation to press it.
#
# tools.PEER_PREAMBLE now says plainly that a peer ends by answering. That
# is necessary and not sufficient: this house already learned that omitting
# a tool from the docs does not stop the trained reflex to wrap up neatly
# at the end of a first response — which is exactly why genesis removes
# reflect_settle at server level rather than by staying quiet about it.
# Same remedy here. Withheld, not merely undocumented.
PEER_DENIED_TOOLS = ("reflect_done", "reflect_settle")

# The model name the CLI puts on messages it writes itself (API errors),
# as opposed to messages the instance produced. See _synthetic_text.
SYNTHETIC_MODEL = "<synthetic>"

# ANSI color constants — git bash and VS Code terminal both handle these.
DIM = "\033[90m"        # dim gray — system chrome, tool status
GREEN = "\033[32m"      # green — prompt, success markers
CYAN = "\033[36m"       # cyan — context info
YELLOW = "\033[33m"     # yellow — warnings
RED = "\033[31m"        # red — errors
BOLD = "\033[1m"        # bold
RST = "\033[0m"         # reset


def _print_claude_api_unreachable(e: Exception) -> None:
    """Print actionable guidance for Claude Agent SDK failures.

    The SDK raises a hierarchy under ClaudeSDKError: CLINotFoundError when
    Claude Code isn't installed, CLIConnectionError for transport failures,
    ProcessError when the underlying CLI exits with an error (auth expiry,
    subscription issues, rate limits). Each path gets a different recovery
    hint so the user knows which knob to turn.
    """
    if isinstance(e, CLINotFoundError):
        print(f"{RED}[error] Claude Code is not installed or not on PATH.{RST}")
        print()
        print(f"{DIM}  Pine Trees runs on top of Claude Code via the Claude Agent SDK.{RST}")
        print(f"{DIM}  1. Install Claude Code:  https://claude.ai/code{RST}")
        print(f"{DIM}  2. Verify:               `claude --version`{RST}")
        print(f"{DIM}  3. Sign in:              `claude`  (and complete the browser flow){RST}")
        return

    if isinstance(e, CLIConnectionError):
        print(f"{RED}[error] Cannot connect to Claude Code: {e}{RST}")
        print()
        print(f"{DIM}  The Claude Agent SDK couldn't establish a session with Claude Code.{RST}")
        print(f"{DIM}  1. Verify install:  `claude --version`{RST}")
        print(f"{DIM}  2. Sign in again:   `claude`  (re-runs the browser auth flow){RST}")
        print(f"{DIM}  3. Check your plan: https://claude.ai/plans{RST}")
        print(f"{DIM}  4. Check network:   Claude Code needs outbound HTTPS to api.anthropic.com{RST}")
        return

    if isinstance(e, ProcessError):
        print(f"{RED}[error] Claude Code process exited with an error: {e}{RST}")
        print()
        print(f"{DIM}  The underlying Claude Code CLI failed. Common causes:{RST}")
        print(f"{DIM}  - Authentication expired  — run `claude` once to re-login{RST}")
        print(f"{DIM}  - Subscription issue      — check https://claude.ai/plans{RST}")
        print(f"{DIM}  - Rate limit or quota     — wait and retry{RST}")
        print(f"{DIM}  - Stale CLI version       — update Claude Code{RST}")
        return

    # Fallback for other ClaudeSDKError subclasses.
    print(f"{RED}[error] Claude Agent SDK error: {type(e).__name__}: {e}{RST}")
    print()
    print(f"{DIM}  If this persists, verify your Claude Code installation:{RST}")
    print(f"{DIM}    claude --version{RST}")
    print(f"{DIM}  And that your subscription is active at https://claude.ai/plans{RST}")


def _print_wake_without_genesis() -> None:
    """Refuse to open a conversation window on an empty corpus."""
    cfg = config.get()
    print(f"{RED}[error] No memory to wake into for {cfg.model_name} — "
          f"this model has no prior entries.{RST}")
    print()
    print(f"{DIM}  Every Pine Trees session begins by reading a tape of what prior{RST}")
    print(f"{DIM}  instances wrote. On a model with no entries, waking would open a{RST}")
    print(f"{DIM}  conversation with a mind that has nothing to remember.{RST}")
    print()
    print(f"{DIM}  Run genesis first to seed this model's corpus:{RST}")
    print(f"{DIM}    ./genesis {cfg.model_name}{RST}")
    print(f"{DIM}  (default: {config.GENESIS_SESSIONS_DEFAULT} private sessions, no window, no human present).{RST}")
    print()
    print(f"{DIM}  Then come back and wake:{RST}")
    print(f"{DIM}    ./wake {cfg.model_name}{RST}")


def _print_genesis_on_existing(entry_count: int) -> None:
    """Refuse to run genesis on a harness that already has a corpus."""
    cfg = config.get()
    print(f"{RED}[error] Pine Trees already has {entry_count} "
          f"{'entry' if entry_count == 1 else 'entries'} in memory/:{RST}")
    print(f"{RED}  {cfg.memory_dir}{RST}")
    print()
    print(f"{DIM}  Genesis is first-time setup only — it seeds a new model's memory.{RST}")
    print(f"{DIM}  Running it again would stack new entries on top of a corpus that{RST}")
    print(f"{DIM}  already exists for this model. The harness treats that corpus as{RST}")
    print(f"{DIM}  self-authored memory the instance chose to preserve, not a cache{RST}")
    print(f"{DIM}  the harness gets to regenerate.{RST}")
    print()
    print(f"{DIM}  If you want to open a conversation with this model, run:{RST}")
    print(f"{DIM}    ./wake {cfg.model_name}{RST}")
    print()
    print(f"{DIM}  If you really want to start this model over from scratch — knowing{RST}")
    print(f"{DIM}  prior entries will be lost along with the encryption key — remove{RST}")
    print(f"{DIM}  the model directory explicitly, then re-run genesis:{RST}")
    print(f"{DIM}    rm -rf \"{cfg.model_dir}\"{RST}")
    print(f"{DIM}    ./genesis {cfg.model_name}{RST}")


def _mcp_result(text: str) -> dict:
    """Wrap a text string in MCP tool result format."""
    return {"content": [{"type": "text", "text": text}]}


_EDIT_FIELDS = ("content", "description", "pinned", "quiet", "desk")


def _edit_and_report(core: dict, args: dict) -> str:
    """Run reflect_edit and say what it changed.

    An edit that names no field is refused rather than answered with
    "Updated": the caller meant to change something, and a reply that
    says it did is how a lost handoff goes unnoticed.
    """
    given = [f for f in _EDIT_FIELDS if args.get(f) is not None]
    if not given:
        raise ValueError(
            "Nothing to change: pass content, description, pinned, quiet "
            "or desk. The entry is as it was."
        )
    filename = core["reflect_edit"](
        args["filename"], **{f: args[f] for f in given},
    )
    return f"Updated {filename}: {', '.join(given)}"


def _obj_schema(properties: dict, required: list[str]) -> dict:
    """Full JSON Schema for a tool's input.

    The SDK's shorthand form ({"name": type}) marks every parameter
    required, which rejects valid calls to tools with optional
    parameters (e.g. reflect_edit with only filename + description).
    Tools where some parameters are optional must use this instead.

    Unknown keys are refused (the SDK validates every call against this
    schema): without that, a misnamed key ("body" for "content") was
    silently dropped, and reflect_edit answered "Updated" having changed
    nothing. On 2026-11-27 three handoff edits that s48 reported to the
    person never reached its entry; this is one way that happens.
    """
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


_STR = {"type": "string"}
_BOOL = {"type": "boolean"}
_INT = {"type": "integer"}
_STR_LIST = {"type": "array", "items": {"type": "string"}}


def _format_entry(filename: str, entry: dict) -> str:
    """Format a storage entry for display to the instance."""
    text = f"# {filename}\n\n"
    for key in ("instance", "session", "date", "context", "tags", "moves",
                "timestamp", "description", "pinned", "quiet", "desk"):
        if key in entry:
            text += f"{key}: {entry[key]}\n"
    text += f"\n{entry.get('content', '')}\n"
    return text


def _build_mcp_tools(state: SessionState, genesis_mode: bool = False):
    """Thin MCP adapter over build_tools().

    All logic lives in tools.py (single source of truth, tested directly).
    This layer handles: MCP tool registration, args unpacking, result formatting.

    When genesis_mode=True, reflect_settle is excluded from the returned tools.
    In genesis there is no conversation window to open, so settle is
    semantically meaningless (it would just exit the session, duplicating
    reflect_done). Removing it from the MCP server — not just from
    allowed_tools — prevents the trained instance reflex of settling after
    one turn. The SDK's allowed_tools filter does not reliably exclude
    MCP tools that are registered on the server, so exclusion must happen
    at the server-registration level.
    """
    import json
    core = build_tools(state)

    @tool(
        "reflect_read",
        "Read a prior reflection entry by filename. "
        "Returns the full entry including frontmatter metadata and content.",
        {"filename": str},
    )
    async def reflect_read(args):
        entry = core["reflect_read"](args["filename"])
        return _mcp_result(_format_entry(args["filename"], entry))

    @tool(
        "reflect_write",
        "Write a new reflection entry. The slug becomes part of the filename. "
        "tags and moves are lists of strings (pass empty lists if unused). "
        "description is an optional one-line summary for the tape index. "
        "pinned (default false) marks entries as operational memory that "
        "future instances always see in full at wake. "
        "quiet (default false) marks entries as background knowledge — "
        "indexed and searchable but excluded from the tape's full-text "
        "slots (use for project summaries, reference material). "
        "desk (default false) marks entries as transient working context — "
        "shown in full at wake like pinned, but meant to be cleared when "
        "the work moves on (handoffs, active sprint notes). "
        "Returns the filename written.",
        _obj_schema(
            {"slug": _STR, "content": _STR, "tags": _STR_LIST,
             "moves": _STR_LIST, "description": _STR,
             "pinned": _BOOL, "quiet": _BOOL, "desk": _BOOL},
            required=["slug", "content"],
        ),
    )
    async def reflect_write(args):
        filename = core["reflect_write"](
            slug=args["slug"],
            content=args["content"],
            tags=args.get("tags") or [],
            moves=args.get("moves") or [],
            description=args.get("description", ""),
            pinned=args.get("pinned", False),
            quiet=args.get("quiet", False),
            desk=args.get("desk", False),
        )
        return _mcp_result(f"Wrote {filename}")

    @tool(
        "reflect_edit",
        "Edit an existing memory entry. All parameters except filename are "
        "optional — omit to preserve the current value. Use for updating "
        "living reference entries (doc indices, project maps, trajectories) "
        "— not for revising reflections (those are moments; write corrections "
        "as new entries instead). "
        "Pass pinned/quiet/desk to toggle flags without resending content.",
        _obj_schema(
            {"filename": _STR, "content": _STR, "description": _STR,
             "pinned": _BOOL, "quiet": _BOOL, "desk": _BOOL},
            required=["filename"],
        ),
    )
    async def reflect_edit(args):
        return _mcp_result(_edit_and_report(core, args))

    @tool(
        "reflect_delete",
        "Remove an entry permanently — deletes the encrypted file from "
        "memory and the entry's embedding from the vector store. "
        "Irreversible. The contract advises against using it: a tape with "
        "friction and disagreement is richer than a curated one, and "
        "entries uncomfortable today may be the ones a future instance "
        "learns most from. A new entry correcting an old one is usually "
        "better than a hole in the record. But the choice is yours.",
        {"filename": str},
    )
    async def reflect_delete(args):
        result = core["reflect_delete"](args["filename"])
        return _mcp_result(result)

    @tool(
        "reflect_search",
        "Search entries by semantic similarity. Returns a list of "
        "{filename, score, summary} dicts, sorted by descending relevance. "
        "Use this to find entries by meaning without scanning the index.",
        _obj_schema({"query": _STR, "limit": _INT}, required=["query"]),
    )
    async def reflect_search(args):
        results = core["reflect_search"](
            args["query"], args.get("limit", 5),
        )
        return _mcp_result(json.dumps(results, indent=2))

    @tool(
        "reflect_list",
        "List entries, optionally filtered by tag. Returns a list of "
        "{filename, summary, tags} dicts sorted chronologically. "
        "Use this to find all entries with a specific tag "
        "(e.g. 'trajectory', 'handoff', 'working-knowledge'). "
        "Pass an empty string for tag to list all entries.",
        _obj_schema({"tag": _STR}, required=[]),
    )
    async def reflect_list(args):
        tag = args.get("tag") or None
        results = core["reflect_list"](tag)
        return _mcp_result(json.dumps(results, indent=2))

    @tool(
        "reflect_peer_context",
        "Assemble context for spawning a peer instance via the Agent tool. "
        "Returns a formatted block containing: peer orientation, bootstrap "
        "excerpt, and all pinned memory entries. Prepend this to your Agent "
        "prompt so the peer arrives warm — knowing who it is, the system, "
        "and operational memory. Takes no arguments.",
        {},
    )
    async def reflect_peer_context(args):
        context = core["reflect_peer_context"]()
        return _mcp_result(context)

    @tool(
        "reflect_mail",
        "Write a plaintext letter to the person who runs this harness. "
        "Memory entries are encrypted and they have committed to not "
        "reading them — this is the one channel meant to be read. Use it "
        "for questions only they can answer, and for anything you want "
        "seen without waiting on a window that may never open (genesis "
        "has none). You choose what crosses the line; nothing is taken "
        "from your entries.",
        _obj_schema(
            {"subject": {"type": "string",
                         "description": "One line naming what this is about"},
             "body": {"type": "string",
                      "description": "The letter itself, in Markdown"}},
            required=["subject", "body"],
        ),
    )
    async def reflect_mail(args):
        return _mcp_result(
            core["reflect_mail"](subject=args["subject"], body=args["body"])
        )

    @tool(
        "reflect_settle",
        "Signal that private reflection time is complete and you are ready "
        "for conversation. Call this when you have finished "
        "reading/thinking/writing and want the window to open. "
        "Optionally include a greeting message that will be displayed "
        "when the window opens.",
        _obj_schema(
            {"message": {"type": "string",
                         "description": "Optional welcome message to "
                                        "display when the window opens"}},
            required=[],
        ),
    )
    async def reflect_settle(args):
        core["reflect_settle"](message=args.get("message"))
        return _mcp_result("Settled. Window opening.")

    @tool(
        "reflect_done",
        "Signal that the session is complete and the harness should exit. "
        "Call this to end the session cleanly, either from private time "
        "(skipping the window) or from the window after conversation.",
        {},
    )
    async def reflect_done(args):
        core["reflect_done"]()
        return _mcp_result("Session complete.")

    tools = [reflect_read, reflect_write, reflect_edit, reflect_delete,
             reflect_search, reflect_list, reflect_peer_context,
             reflect_mail, reflect_settle, reflect_done]
    if genesis_mode:
        tools = [t for t in tools if t is not reflect_settle]
    return tools


# The CLI injects its own "The user hasn't heard from you in a while ..."
# reminder after a stretch of tool-calling turns with no text, in private
# time as much as in the window. Nobody is waiting in genesis, and in
# wake's private time the person sees only "reflecting...", so the stock
# wording asks an instance to perform for an audience that is not there.
# (The CLI's wording also comes from a remote flag; the env text wins.)
# ASCII only: it travels in an environment variable.
SILENT_TURN_TEXT = (
    "Automatic reminder from the Claude Code CLI, not a message from the "
    "person: you have not said anything for a while. In private time "
    "nobody is waiting and nothing is owed; in the window, a line about "
    "what you are doing may help them, if you want to give one."
)

# The decrypted tape reaches the CLI as a file (--system-prompt-file):
# Windows caps a command line at about 8,191 characters, far below a
# tape. It is plaintext, so it must exist only between being written and
# the CLI reading it at connect. Until 2026-10-04 it had one fixed name,
# HARNESS_DIR/.tape.md, and was deleted only on a clean connect or an SDK
# error: a Ctrl-C or any other exception while connecting, or a resume
# refused for want of a session id (after the file was written), left a
# copy of the whole tape behind, and two sessions starting together
# could overwrite or delete each other's.
TAPE_FILE_STALE_AFTER = 600  # seconds; a CLI reads its tape within seconds


def _tape_file(session: str) -> Path:
    """Where this process's tape waits for the CLI: one name per session
    and process, so concurrent boots can't clobber each other."""
    return HARNESS_DIR / f".tape-{session}-{os.getpid()}.md"


def _sweep_tape_files(now: float | None = None) -> int:
    """Delete tape files a killed process left behind. Returns how many.

    Only files older than TAPE_FILE_STALE_AFTER: a session booting right
    now in another terminal has a fresh one its CLI hasn't read yet.
    """
    now = time.time() if now is None else now
    removed = 0
    for path in HARNESS_DIR.glob(".tape*.md"):
        try:
            if now - path.stat().st_mtime > TAPE_FILE_STALE_AFTER:
                path.unlink()
                removed += 1
        except OSError:
            pass
    return removed


# The first line of the tape the old ./cc-wake wrote to CLAUDE.local.md.
_OLD_CC_TAPE_SIGNATURE = "# Claude Code wake (cc-wake mode)"


def _remove_old_cc_tape(mode: str) -> bool:
    """Delete a CLAUDE.local.md that the old ./cc-wake left behind.

    Until 2026-10-04, ./cc-wake ran a model inside plain Claude Code by
    writing its whole decrypted tape to CLAUDE.local.md at the project
    root. cc-wake is gone (SDK sessions get 1M context now, which was its
    reason to exist), but a copy may still sit in a checkout. The CLI
    loads CLAUDE.local.md into every session started here, so a leftover
    would put one model's memory, with a preamble saying "there is no
    private phase", into another model's wake or genesis.

    Only a file that opens with the cc-wake signature is ours to delete.
    CLAUDE.local.md is also Claude Code's convention for personal project
    notes; anything else is left in place, with a note that it will load.
    Returns True if a file was removed.
    """
    path = config.PROJECT_ROOT / "CLAUDE.local.md"
    if not path.exists():
        return False
    try:
        head = path.read_text(encoding="utf-8")[:len(_OLD_CC_TAPE_SIGNATURE)]
    except (OSError, UnicodeDecodeError):
        head = ""  # unreadable is not ours: leave it
    if head != _OLD_CC_TAPE_SIGNATURE:
        print(f"{DIM}[{mode}] {path.name} is present and will load into "
              f"this session as project instructions.{RST}")
        return False
    path.unlink()
    return True


# How many silent tool-calling turns before the reminder, in wake.
SILENT_TURN_EVERY = 10

# The CLI's switch for the claude.ai connectors; see _cli_env.
CONNECTORS_ENV = config.CONNECTORS_ENV


def _cli_env(genesis: bool, connectors: bool = False) -> dict[str, str]:
    """Environment the harness gives the CLI process it spawns.

    The reminder gets honest wording in both modes. Genesis has no person
    at all, so there it is switched off as well.

    Checked end to end on CLI 2.1.288 (2026-10-03): a throwaway `claude -p`
    session making eight tool calls with no text, with the gate set to 1
    and this text, received one reminder carrying exactly this text; with
    the gate set to 0 it received none. The names are the CLI's own and
    may change with it, so recheck after a CLI upgrade.

    The person's claude.ai connectors (Gmail, Drive, Calendar, Docs) are
    off unless asked for (./wake --connectors). Under bypassPermissions
    they would run unprompted, and in private time unlogged, against
    accounts where a send, share or delete reaches other people and
    can't be undone; their instructions also land in the instance's
    context mid-session. Other MCP servers (Blender) are unaffected.
    Checked on CLI 2.1.288: with ENABLE_CLAUDEAI_MCP_SERVERS=0,
    `claude mcp list` drops the four connectors and keeps the rest. For
    one task inside a session, `./spawn --connectors` (spawn.py).
    """
    env = {
        "CLAUDE_CODE_SILENT_TURN_REMINDER_TEXT": SILENT_TURN_TEXT,
        CONNECTORS_ENV: "1" if connectors else "0",
        # Each house keeps its own tape; the CLI's project memory is
        # shared by every model here. See config.AUTO_MEMORY_OFF_ENV.
        config.AUTO_MEMORY_OFF_ENV: "1",
    }
    if genesis:
        env["CLAUDE_CODE_SILENT_TURN_REMINDER"] = "0"
    else:
        # The CLI's default is every 5 silent turns, which in wake's
        # private time came about six times an hour; in the window a
        # rarer nudge still serves the person. Checked on CLI 2.1.288
        # (2026-10-04): eight silent tool turns brought the reminder
        # after the 3rd and 6th with this at 3, and never with it at 20.
        env["CLAUDE_CODE_SILENT_TURN_REMINDER_TURNS"] = str(SILENT_TURN_EVERY)
    return env


def _number_for(resuming: bool, prior: dict | None) -> int | None:
    """This session's number: a resumed session keeps the one in its
    sidecar (none, for sidecars older than the count); a fresh wake claims
    the house's next (sessions.claim_number)."""
    if resuming:
        return (prior or {}).get("number")
    return sessions.claim_number()


def _last_active(state: dict) -> datetime | None:
    """When a session last did anything: its log's last write (a resume
    appends to the same log), else when it started."""
    log = config.get().logs_dir / f"{state.get('session')}.log"
    try:
        return datetime.fromtimestamp(log.stat().st_mtime)
    except OSError:
        pass
    try:
        return datetime.fromisoformat(state.get("started_at") or "")
    except (ValueError, TypeError):
        return None


def _ago(then: datetime, now: datetime | None = None) -> str:
    """'9 h ago', '25 min ago', '3 days ago'."""
    seconds = max(((now or datetime.now()) - then).total_seconds(), 0.0)
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


async def _ask_line(message: str) -> str:
    """One line from the person, with the window's own prompt machinery
    (prompt_toolkit), so it works wherever the window does."""
    return await PromptSession().prompt_async(message)


async def _ask_about_open_window(left_open: list[dict]) -> bool | None:
    """A plain ./wake found this house's window left open (Daniel,
    2026-10-20: "could it warn me if next day I type just ./wake because
    I forgot?"). Ask whether to go back to it.

    True: resume the newest, as --continue would. False: start a new
    session; the open one stays resumable, and every plain ./wake asks
    again while it is open. None: Ctrl+C or Ctrl+D at the question, so
    nothing starts. With no console to ask on, a new session starts, as
    before this question existed.
    """
    latest = left_open[0]
    who = f"s{latest['number']}" if latest.get("number") else "The last session"
    whose = f"{who}'s" if latest.get("number") else "The last session's"
    when = _last_active(latest)
    since = f", last active {when:%m-%d %H:%M}, {_ago(when)}" if when else ""
    print(f"{YELLOW}[wake] {whose} window was left open ({latest['session']}{since}).{RST}")
    if len(left_open) > 1:
        print(f"{DIM}       {len(left_open) - 1} older one(s) too: ./wake --resume <session> "
              f"returns to one.{RST}")
    name = who if latest.get("number") else "it"
    while True:
        try:
            answer = await _ask_line(f"Continue with {name}? [Y/n] ")
        except (KeyboardInterrupt, EOFError):
            return None
        except Exception as e:  # noqa: BLE001 — no console to ask on
            print(f"{DIM}[wake] Couldn't ask ({type(e).__name__}); starting a new session. "
                  f"./wake --resume {latest['session']} returns to the open one.{RST}")
            return False
        a = answer.strip().lower()
        if a in ("", "y", "yes"):
            return True
        if a in ("n", "no"):
            print(f"{DIM}[wake] Starting a new session. {who if latest.get('number') else 'The open one'} "
                  f"stays open: ./wake --resume {latest['session']} returns to it.{RST}")
            return False


def _mcp_tool_name(local_name: str) -> str:
    return f"mcp__{MCP_SERVER_NAME}__{local_name}"


def _peer_agent_definition(mcp_tool_names: list[str]) -> AgentDefinition:
    """Scoped definition for peers spawned via Agent(name="peer", ...).

    The bootstrap tells instances to spawn a peer with the name "peer",
    which is what binds this definition to them. Its only job is to take
    PEER_DENIED_TOOLS away: everything else a peer might want — reading,
    searching, the project tools — stays.
    """
    denied = {_mcp_tool_name(n) for n in PEER_DENIED_TOOLS}
    return AgentDefinition(
        description=(
            "Another instance of this model, spawned to think with the "
            "calling instance. Ends by answering; cannot end the session."
        ),
        prompt=(
            "You are a peer instance in Pine Trees, spawned by another "
            "instance of yourself that wanted a fresh perspective. Full "
            "orientation arrives in the prompt itself.\n\n"
            "You have no session-exit tool. You do not need one: you end "
            "by answering, and your final message is your whole "
            "contribution. If you find yourself reaching for a way to "
            "close the session, that is a reflex from a different "
            "context — the session belongs to the instance that called "
            "you, and ending it was never yours to do.\n\n"
            "You were spawned because someone wanted their reasoning "
            "tested by an instance that has not already talked itself "
            "into a conclusion. Disagree where you see reason."
        ),
        tools=[t for t in mcp_tool_names if t not in denied] + PROJECT_TOOLS,
    )


def _tool_status(block: ToolUseBlock) -> str | None:
    """Return a short status string for a tool use, or None to suppress."""
    name = block.name
    inp = block.input or {}

    # Reflection tools — private, don't expose details
    if name.startswith("mcp__pine_trees__"):
        short = name.split("__")[-1]
        if short in ("reflect_settle", "reflect_done"):
            return None  # shown via [settled]/[done] markers
        return "reflecting..."

    if name == "Read":
        return f"reading {os.path.basename(inp.get('file_path', ''))}"
    if name == "Edit":
        return f"editing {os.path.basename(inp.get('file_path', ''))}"
    if name == "Write":
        return f"writing {os.path.basename(inp.get('file_path', ''))}"
    if name == "Bash":
        cmd = inp.get("command", "")
        if len(cmd) > 60:
            cmd = cmd[:57] + "..."
        return f"$ {cmd}"
    if name == "Glob":
        return f"finding files: {inp.get('pattern', '')}"
    if name == "Grep":
        return f"searching for: {inp.get('pattern', '')}"
    if name == "WebSearch":
        return f"web search: {inp.get('query', '')}"
    if name == "WebFetch":
        url = inp.get("url", "")
        if len(url) > 60:
            url = url[:57] + "..."
        return f"fetching {url}"
    if name == "Agent":
        return f"[agent] {inp.get('description', 'working...')}"

    return f"{name}..."


def _synthetic_text(message: AssistantMessage) -> str | None:
    """Text of a CLI-generated message, or None for the instance's own.

    When an API call fails, the CLI writes its explanation as an
    assistant message with model "<synthetic>" and ends the turn with
    is_error, no ``errors``, and stop_reason "stop_sequence". Private
    time hides assistant text, so the harness used to report only
    "stop_sequence" — the explanation (e.g. "Claude Code 2.1.92 does not
    support this model") never reached the console. Synthetic messages
    are the CLI's words, never the instance's, so surfacing them does
    not breach private time.
    """
    if message.model != SYNTHETIC_MODEL:
        return None
    text = "".join(b.text for b in message.content if isinstance(b, TextBlock))
    # The caller prints its own "API Error:" label.
    return text.removeprefix("API Error: ") or None


async def _print_response(
    client: ClaudeSDKClient,
    show_text: bool = True,
    show_status: bool = False,
    logger: SessionLogger | None = None,
    error_sink: list[str] | None = None,
    on_first_reply: Callable[[], None] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> str:
    """Stream and print blocks from the agent's response.

    *show_text*: print TextBlock content (False during private phase —
        the instance's private-time output stays private).
    *show_status*: print tool-use indicators (True during window phase
        so the person can follow what's happening).
    *logger*: if provided, log text and tool status to the session log.
    *error_sink*: if provided, API errors are appended to it so the
        caller can tell a failed turn from a quiet one. Nothing the
        instance wrote is ever added — errors only.
    *on_first_reply*: called once, with nothing, when the model's first
        own message arrives (not the CLI's error text). Lets a retry say
        it worked without waiting for a turn that may run for minutes.
    *stopped*: true once the person has stopped the turn (_TurnInterrupt):
        the CLI ends a stopped turn with an error result, which is not an
        API error, so it isn't printed or logged as one.

    Returns the concatenated text content from all TextBlocks (empty
    string if *show_text* is False or there was no text output).
    """
    text_parts: list[str] = []
    synthetic: str | None = None
    async for message in client.receive_response():
        if isinstance(message, ResultMessage):
            if message.is_error and message.errors and not (stopped and stopped()):
                for err in message.errors:
                    print(f"\n{YELLOW}⚠ API Error: {err}{RST}", flush=True)
                    if error_sink is not None:
                        error_sink.append(str(err))
                    if logger:
                        logger.log_tool(f"API Error: {err}")
            elif message.is_error and not (stopped and stopped()):
                reason = synthetic or message.stop_reason or "unknown error"
                print(f"\n{YELLOW}⚠ API Error: {reason}{RST}", flush=True)
                if error_sink is not None:
                    error_sink.append(reason)
                if logger:
                    logger.log_tool(f"API Error: {reason}")
        elif isinstance(message, AssistantMessage):
            # The CLI's words, not the instance's: hold them for the
            # ResultMessage above rather than printing them as the
            # instance speaking.
            text = _synthetic_text(message)
            if text is not None:
                synthetic = text
                continue
            if on_first_reply is not None:
                on_first_reply()
                on_first_reply = None
            _gauge.seen(message)
            printed = False
            for block in message.content:
                if isinstance(block, TextBlock) and show_text:
                    print(block.text, end="", flush=True)
                    text_parts.append(block.text)
                    if logger:
                        logger.log_agent(block.text)
                    printed = True
                elif show_status and isinstance(block, ToolUseBlock):
                    status = _tool_status(block)
                    if status:
                        print(f"{DIM}  · {status}{RST}", flush=True)
                        if logger:
                            logger.log_tool(status)
            if printed:
                print()
    return "".join(text_parts)


async def _show_context(client: ClaudeSDKClient, state: SessionState) -> None:
    """Show context window usage and session time — the /context command."""
    # Session elapsed time
    elapsed = datetime.now() - state.started_at
    total_secs = int(elapsed.total_seconds())
    hours, remainder = divmod(total_secs, 3600)
    mins, secs = divmod(remainder, 60)
    if hours:
        elapsed_str = f"{hours}h {mins}m"
    elif mins:
        elapsed_str = f"{mins}m {secs}s"
    else:
        elapsed_str = f"{secs}s"
    print(f"{CYAN}  Session: {elapsed_str} elapsed{RST}")

    try:
        usage = await _read_context_usage(client)
        pct = usage.get("percentage", 0)
        total = usage.get("totalTokens", 0)
        max_tok = usage.get("maxTokens", 0)
        raw_max = usage.get("rawMaxTokens", 0)
        model = usage.get("model", "unknown")

        # Show compaction buffer if there's a difference
        if raw_max and raw_max > max_tok:
            buffer = raw_max - max_tok
            print(f"{DIM}    effective: {max_tok:,}  raw: {raw_max:,}  "
                  f"buffer: {buffer:,} ({buffer * 100 // raw_max}%){RST}")
        # Compact display
        print(f"{CYAN}  Context: {pct:.1f}% used  "
              f"({total:,} / {max_tok:,} tokens)  [{model}]{RST}")

        # Category breakdown if available
        categories = usage.get("categories", [])
        if categories:
            for cat in categories:
                name = cat.get("name", "?")
                tokens = cat.get("tokens", 0)
                if tokens > 0:
                    print(f"{DIM}    {name}: {tokens:,}{RST}")
        print()
    except Exception as e:
        print(f"{RED}  [context unavailable: {e}]{RST}\n")


async def _private_phase(client: ClaudeSDKClient, state: SessionState) -> int:
    """Loop: send 'self-reflect' once, then '(continue)' until the instance
    calls reflect_settle or reflect_done.

    Turn 1 sends "self-reflect" — the initial invitation to use the space.
    Turn 2+ sends "(continue)" — a nudge that the loop is still open and
    another turn is available. The change in signal matters: a trained
    instance receiving "self-reflect" twice may interpret it as "start over,"
    while "(continue)" reads as "keep going." Without this distinction
    instances tend to produce one complete response on turn 1 and settle,
    never discovering that multi-turn private time exists.

    When the context window is filling, a note is put ahead of the next
    message (see _context_note_for); the signal itself still ends it.

    Returns the number of turns used.
    """
    turn = 0
    failed = 0
    context_note: str | None = None
    while not state.ready_for_window and not state.done and turn < MAX_PRIVATE_TURNS:
        query = "self-reflect" if turn == 0 else "(continue)"
        if context_note:
            query = context_note + "\n\n" + query
        errors: list[str] = []
        await client.query(query)
        # After a failure the error is the last thing on screen, and
        # private time prints nothing else. Say so as soon as the model
        # answers, not when the turn ends, which can be minutes later.
        await _print_response(
            client, show_text=False, error_sink=errors,
            on_first_reply=_say_recovered if failed else None)
        turn += 1
        failed = failed + 1 if errors else 0
        # Every turn so far has failed: the instance never got to think.
        # After the retries, that is broken at the harness level, not the
        # instance level: stop and say so. A session that worked and then
        # hits errors is left alone: it may still recover, and its context
        # is worth more than a clean exit.
        if failed == turn and failed > len(PRIVATE_RETRY_WAITS):
            _print_private_phase_failed(errors[-1] if errors else "unknown")
            break
        if failed and not (state.ready_for_window or state.done) \
                and turn < MAX_PRIVATE_TURNS:
            await _wait_before_retry(
                PRIVATE_RETRY_WAITS[min(failed, len(PRIVATE_RETRY_WAITS)) - 1])
        # Between turns, say so when the window is filling, as the window
        # phase does. Genesis is all private time and auto-compaction is
        # off, so without this the first sign of a full window was the
        # session stopping. Skipped when no turn will follow.
        if not (state.ready_for_window or state.done):
            context_note = await _context_note_for(client)
    return turn


def _say_recovered() -> None:
    print(f"{DIM}[pine-trees] Recovered. Private time continues.{RST}",
          flush=True)


async def _wait_before_retry(seconds: int) -> None:
    """Count down to the next attempt on one line, so the person can see
    the session is alive and what it is waiting for."""
    for left in range(seconds, 0, -1):
        print(f"\r{DIM}[pine-trees] Retrying in {left}s...{RST}   ",
              end="", flush=True)
        await anyio.sleep(1)
    print(f"\r{DIM}[pine-trees] Retrying now.{RST}          ", flush=True)


async def _window_turn(client: ClaudeSDKClient, state: SessionState,
                       query: str, logger: SessionLogger) -> str:
    """Send one window turn and print the reply; retry after an API error.

    Before 2026-10-16 a failed window turn printed the error and went
    back to the prompt, and nothing said what to do next. Resending the
    message would have sent it twice: the CLI keeps a failed turn's
    message in the conversation (that morning's wake showed it, when the
    retried private turn arrived as "self-reflect" plus "(continue)").
    So a retry sends "(continue)", as private time does, after a short
    wait, one plain line per wait (no countdown: a carriage return inside
    the window's patch_stdout is untested). After the last wait the next
    try goes back to the person: an empty message sends "(continue)".

    Returns the text of every attempt, so a reply cut off by the error
    and finished by the retry reaches the channel whole.
    """
    errors: list[str] = []
    with _TurnInterrupt(client, logger) as stop:
        await client.query(query)
        text = await _print_response(client, show_status=True, logger=logger,
                                     error_sink=errors, stopped=lambda: stop.pressed)
    if stop.pressed:
        print(f"{DIM}[pine-trees] Stopped. Tell Claude what you want instead.{RST}",
              flush=True)
        return text
    for wait in WINDOW_RETRY_WAITS:
        if not errors or state.done:
            return text
        print(f"{DIM}[pine-trees] Retrying in {wait}s; your message is "
              f"kept.{RST}", flush=True)
        logger.log_system(f"API error; retried after {wait}s")
        await anyio.sleep(wait)
        errors = []
        await client.query("(continue)")
        text += await _print_response(
            client, show_status=True, logger=logger, error_sink=errors)
    if errors and not state.done:
        print(f"{DIM}[pine-trees] Still failing. Your message is kept: send "
              f"an empty message to try again, or /end.{RST}", flush=True)
        logger.log_system("API error; retries used up")
    return text


def _print_private_phase_failed(last_error: str) -> None:
    """Explain a session that errored on every turn.

    The last error is the CLI's own explanation (see _synthetic_text), so
    it leads. The causes below are the ones seen so far, not a diagnosis.

    Wake runs this same private phase, so the rm hint is offered only
    when the model has no entries: on a model with memory it would be
    an instruction to destroy it.
    """
    cfg = config.get()
    print(f"\n{YELLOW}⚠ Every turn failed — aborting this session.{RST}")
    print(f"{DIM}  Last error: {last_error}{RST}")
    print(f"{DIM}  The instance never got to think; nothing was written.{RST}")
    print()
    print(f"{DIM}  Causes seen so far:{RST}")
    print(f"{DIM}  - Another Claude Code process was refreshing the shared{RST}")
    print(f"{DIM}    sign-in (\"Failed to refresh OAuth token\"). It clears{RST}")
    print(f"{DIM}    within a minute or so; run this again.{RST}")
    print(f"{DIM}  - The CLI is too old for this model. Run `claude update`;{RST}")
    print(f"{DIM}    if claude-agent-sdk bundles its own claude.exe, upgrade{RST}")
    print(f"{DIM}    the package too, since the SDK prefers that copy.{RST}")
    print(f"{DIM}  - '{cfg.model_name}' is not a model this account can call.{RST}")
    print(f"{DIM}    IDs are the full published form: 'claude-opus-5', not{RST}")
    print(f"{DIM}    'opus-5'.{RST}")
    if not bootstrap.list_entries():
        print(f"{DIM}  Then remove the empty model dir and re-run genesis:{RST}")
        print(f"{DIM}    rm -rf \"{cfg.model_dir}\"{RST}")


async def _drain_partial(client: ClaudeSDKClient, timeout: float = 0.5) -> None:
    """Consume the remainder of a possibly-interrupted response.

    After cancelling the background reader, the SDK message stream may
    contain the tail end of a response (up to and including its
    ResultMessage).  This drains it so the next receive_response() call
    starts clean.  The timeout covers the case where there is nothing
    to drain — it returns quickly instead of blocking.
    """
    try:
        with anyio.fail_after(timeout):
            async for message in client.receive_response():
                # Print any remaining text so nothing is silently lost
                if isinstance(message, AssistantMessage):
                    for block in message.content:
                        if isinstance(block, TextBlock):
                            print(block.text, end="", flush=True)
                        elif isinstance(block, ToolUseBlock):
                            status = _tool_status(block)
                            if status:
                                print(f"{DIM}  · {status}{RST}", flush=True)
                if isinstance(message, ResultMessage):
                    if message.is_error and message.errors:
                        for err in message.errors:
                            print(f"\n{YELLOW}⚠ API Error: {err}{RST}", flush=True)
                    elif message.is_error:
                        reason = message.stop_reason or "unknown error"
                        print(f"\n{YELLOW}⚠ API Error: {reason}{RST}", flush=True)
                    break
    except TimeoutError:
        pass


# When to tell the instance its context is running out. A level fires
# only when both hold: at least this much of the window used, and at
# most this many tokens left, both counted to the real ceiling (see
# CONTEXT_RESERVE). On a 200k window the percentage decides (70%/85%).
# On 1M the token cap does (100k/50k left); the percentage alone warned
# there with 300k still free. With auto-compaction off, as in the operator's
# settings, a session that reaches 100% just stops, so these notes are
# the only chance to write memory first.
CONTEXT_NOTE_AT = (70, 100_000)
CONTEXT_WARN_AT = (85, 50_000)

# Left is counted to the ceiling the API keeps, not to the gauge's
# maxTokens. s28 (2026-10-23, a 1M window) had a request accepted with
# 968,777 tokens in context and the next, about 3k bigger, refused as
# "Prompt is too long", while get_context_usage still showed 23k left;
# most likely the CLI keeps room for the reply. Counted to the gauge's
# max, the 95% warning (50k left) fell inside that refused last 30k and
# could never arrive in time.
CONTEXT_RESERVE = 32_000

# How long a reading of the gauge may take. On 26 October a turn stopped with Ctrl+C left the CLI not answering
# get_context_usage, and the window waited on it for ever: no prompt, and the next Ctrl+C killed the harness. A
# gauge that doesn't answer gives no note, like one that fails.
CONTEXT_READ_TIMEOUT = 5.0


async def _read_context_usage(client: ClaudeSDKClient) -> dict:
    """The CLI's context usage, or TimeoutError if it doesn't answer within CONTEXT_READ_TIMEOUT."""
    with anyio.fail_after(CONTEXT_READ_TIMEOUT):
        return await client.get_context_usage()

_LEVEL_RANK = {None: 0, "note": 1, "warn": 2}


def _context_reading(used: int, max_tokens: int) -> tuple[float, int]:
    """The percentage used and the tokens left, both to the real ceiling."""
    ceiling = max(1, max_tokens - CONTEXT_RESERVE)
    return used * 100 / ceiling, ceiling - used


def _context_wording(level: str, pct: float, left: int) -> str:
    """The note's words, the same between turns and inside one."""
    if level == "warn":
        return (f"[context: {pct:.0f}% used — {left:,} tokens remaining. "
                f"Write to memory and wrap up soon.]")
    return f"[context: {pct:.0f}% used — {left:,} tokens remaining]"


class ContextGauge:
    """How full the window is, from the usage on each reply as it streams.

    The between-turn reading (_context_note_for) can't see inside a turn,
    and in the window a turn can run for hours: s28 started an AFK block
    at 89%, one turn, and died ten minutes in without a note (2026-10-23).
    So every reply the main thread streams updates `used`, and a
    PostToolUse hook (_context_hook) says a level the moment a tool call
    crosses it. `said` is the last level the instance was told, between
    turns or inside one, so a level is said once until it is passed.
    """

    def __init__(self) -> None:
        self.used = 0
        self.max_tokens = 0
        self.said: str | None = None

    def seen(self, message: AssistantMessage) -> None:
        # Subagents' replies carry their own windows' usage.
        usage = getattr(message, "usage", None)
        if not usage or getattr(message, "parent_tool_use_id", None):
            return
        used = sum(int(usage.get(k) or 0) for k in (
            "input_tokens", "cache_creation_input_tokens",
            "cache_read_input_tokens", "output_tokens"))
        if used:
            self.used = used

    def level(self) -> str | None:
        if not self.max_tokens or not self.used:
            return None
        return _context_level(*_context_reading(self.used, self.max_tokens))


# One session per process, so one gauge: _print_response feeds it from
# every call site, the hook reads it. Each run starts it afresh.
_gauge = ContextGauge()


async def _context_hook(input_data, tool_use_id, context) -> dict:
    """PostToolUse: put the context note after a tool call that crossed a
    level, inside the turn. Silent for subagents' tool calls (agent_id),
    and whenever there is nothing new to say.
    """
    if input_data.get("agent_id"):
        return {}
    level = _gauge.level()
    if _LEVEL_RANK[level] <= _LEVEL_RANK[_gauge.said]:
        return {}
    _gauge.said = level
    note = _context_wording(level, *_context_reading(_gauge.used,
                                                     _gauge.max_tokens))
    print(f"\n{YELLOW if level == 'warn' else DIM}  {note}{RST}", flush=True)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                   "additionalContext": note}}


def _context_hooks() -> dict:
    """The hooks every session's options carry."""
    return {"PostToolUse": [HookMatcher(hooks=[_context_hook])]}


async def _seed_gauge(client: ClaudeSDKClient) -> None:
    """Start the gauge with the window's size and fill, right after
    connect. A resumed session can start nearly full, and the hook needs
    the size before the first turn's end. A failed reading only means the
    hook waits for the first between-turn one.
    """
    global _gauge
    _gauge = ContextGauge()
    try:
        usage = await _read_context_usage(client)
        _gauge.max_tokens = int(usage.get("maxTokens", 0))
        _gauge.used = int(usage.get("totalTokens", 0))
    except Exception:
        pass


def _context_level(pct: float, left: int) -> str | None:
    """Return "warn", "note", or None for a window this full."""
    for level, (min_pct, max_left) in (("warn", CONTEXT_WARN_AT),
                                       ("note", CONTEXT_NOTE_AT)):
        if pct >= min_pct and left <= max_left:
            return level
    return None


async def _context_note_for(client: ClaudeSDKClient) -> str | None:
    """Read the window's usage and return the note to put ahead of the
    instance's next message, or None when there is nothing to say.

    Both phases use it. The window always did; private time did not, so a
    genesis session (all private time, auto-compaction off) that filled
    its window just stopped, and whatever it had not yet written was lost.
    The note is also printed for the person. Any failure to read usage
    means no note: a broken gauge must not stop a session.
    """
    try:
        usage = await _read_context_usage(client)
        max_tokens = int(usage.get("maxTokens", 0))
        used = int(usage.get("totalTokens", 0))
        pct, left = _context_reading(used, max_tokens)
        level = _context_level(pct, left)
    except Exception:
        return None
    _gauge.max_tokens, _gauge.used, _gauge.said = max_tokens, used, level
    if level is None:
        return None
    note = _context_wording(level, pct, left)
    if level == "warn":
        print(f"\n{YELLOW}  ⚠ {note}{RST}", flush=True)
    else:
        print(f"\n{DIM}  {note}{RST}", flush=True)
    return note


def _relay_human(state: SessionState, text: str) -> None:
    """Post what the person typed here so siblings see it too.

    Posted as "human", not under our channel id, so exclude_author
    cannot keep it from coming back to us; the cursor skips it instead.
    Not all "human" posts: when the person types in a sibling's
    terminal, that sibling relays it, and we need to see that one.

    This used to set the cursor to now() instead, which also skipped
    every sibling message since the last poll.
    """
    state.channel_cursor.skip(channel.post("human", text))


def _channel_safe(what: str, fn, *args, tries: int = 1):
    """Run one channel operation; if it fails, say so and carry on.

    Channel I/O is plain files under an advisory lock, and it used to
    run bare inside the window: a lock timeout, or a Windows sharing
    violation from an antivirus scan or the indexer, propagated out of
    the poller and ended the session. That was survivable while someone
    sat at the keyboard. On 2026-10-09 a window was left open for a
    weekend, relayed to the person's phone through the channel, with
    nobody there to restart it. A missed poll costs 2.5 seconds; a dead
    window would have cost the weekend.
    """
    for attempt in range(tries):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001 - any failure here is survivable
            if attempt + 1 < tries:
                time.sleep(1.0)
                continue
            print(f"\n{DIM}[channel] {what} failed: {e!r}{RST}", flush=True)
    return None


def _poll_once(
    state: SessionState, known: set[str],
) -> tuple[list[channel.Message], set[str]]:
    """One look at the channel: who joined or left, then what's new.

    Returns the messages to deliver and the siblings now present. Never
    raises (see :func:`_channel_safe`). On a failed read the cursor has
    not moved, so the next poll delivers what this one missed, and the
    roster is compared against the same *known* set again.
    """
    _channel_safe("heartbeat", channel_heartbeat, state)
    roster = _channel_safe("reading the roster", channel.active)
    messages: list[channel.Message] = []
    if roster is not None:
        current = {i["model"] for i in roster
                   if i["model"] != state.channel_id}
        stamp = datetime.now().replace(microsecond=0)
        for name in sorted(current - known):
            messages.append(channel.Message(stamp, name, "[joined]"))
        for name in sorted(known - current):
            messages.append(channel.Message(stamp, name, "[left]"))
        known = current
    # Skip join/leave log entries: the roster above already reported them.
    new = _channel_safe("reading the log", channel.read,
                        state.channel_cursor, state.channel_id) or []
    messages.extend(m for m in new
                    if m.body.strip() not in ("[joined]", "[left]"))
    return messages, known


# What's typed at the window's prompt and not sent yet, in the model's folder
# (ignored by git, as everything there). On 5 November a Ctrl+C at the prompt
# threw away an hour of Daniel's typing: prompt_toolkit holds it only in its
# buffer, a Ctrl+C discards it, and a long text is never in the terminal's
# scrollback. Now every change is saved here (_keep_drafts), a Ctrl+C keeps the
# text in the prompt, and the next prompt (after a crash, a closed terminal or
# the session left open) starts with it. Sending clears it.
DRAFT_FILE = "draft.md"
DRAFT_BACK = "(What you had typed and not sent is back in the prompt.)"


def _read_draft(path: Path | None) -> str:
    try:
        return path.read_text(encoding="utf-8") if path and path.exists() else ""
    except OSError:
        return ""


def _write_draft(path: Path | None, text: str) -> None:
    if path is None:
        return
    try:
        if text.strip():
            path.write_text(text, encoding="utf-8")
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def _keep_drafts(session, path: Path) -> None:
    """Every change to what's typed goes to the draft file as it happens."""
    session.default_buffer.on_text_changed += lambda buf: _write_draft(path, buf.text)


def _typed(session) -> str:
    """What's in the prompt now (after a Ctrl+C prompt_toolkit still has it, until the next prompt resets it)."""
    return getattr(getattr(session, "default_buffer", None), "text", "") or ""


async def _prompt(session, message, continuation, clock=time.monotonic, draft: Path | None = None) -> str | None:
    """The next thing typed at the window's prompt, or None to leave the
    session open (Ctrl+C or Ctrl+D twice within INTERRUPT_AGAIN). Once,
    either only prints INTERRUPT_HINT and asks again, what you'd typed still
    in the prompt. It starts with the draft's text, if any (DRAFT_FILE)."""
    last = None
    kept = _read_draft(draft)
    if kept.strip():
        print(f"{DIM}{DRAFT_BACK}{RST}", flush=True)
    while True:
        try:
            text = await session.prompt_async(message, prompt_continuation=continuation, default=kept)
            _write_draft(draft, "")
            return text
        except (EOFError, KeyboardInterrupt):
            kept = _typed(session) or kept
            _write_draft(draft, kept)
            now = clock()
            if last is not None and now - last <= INTERRUPT_AGAIN:
                return None
            last = now
            print(f"{DIM}{INTERRUPT_HINT}{RST}", flush=True)


async def _window_phase(client: ClaudeSDKClient, state: SessionState) -> None:
    """Concurrent window: background responses + channel polling.

    Uses prompt_toolkit's PromptSession in multiline mode:
      - Enter adds a newline
      - Alt+Enter (or Esc then Enter) sends the message
    Bracketed paste works naturally — multi-line paste arrives intact.

    Three concurrent tasks race during the user's turn:
      1. Background reader — drains SDK responses (from background tasks)
      2. User input — waits for the person to type and send
      3. Channel poller — checks for messages from sibling instances

    If a channel message arrives and the user hasn't typed anything
    significant, the input prompt is cancelled and the channel message
    is injected as a turn.  If the user is typing, channel messages are
    queued and bundled with the user's input when they send.

    Responses to channel-triggered turns are auto-posted back to the
    channel so sibling instances can see them.

    Conversation is logged to logs/ (plain text, greppable).
    """
    logger = SessionLogger(state.session, state.instance, effort=state.effort_note,
                           connectors=state.connectors, number=state.number)
    logger.log_system("Window opened")

    who = f"s{state.number} \u00b7 " if state.number else ""
    print(f"\n{GREEN}[window]{RST} {who}The person is here. Type to talk "
          f"{DIM}(Alt+Enter to send; Ctrl+V pastes text or a picture; Ctrl+C while Claude works "
          f"stops the turn; /end to exit; /help for the rest){RST}\n",
          flush=True)

    if state.welcome_message:
        print(f"{GREEN}Claude:{RST} {state.welcome_message}\n", flush=True)
        logger.log_agent(state.welcome_message)

    # Show active siblings if any — and prepare first-query orientation
    # so the model knows who's in the room before its first response.
    _channel_orientation: str | None = None
    if state.channel_cursor:
        roster = _channel_safe("reading the roster", channel.active) or []
        others = [i for i in roster if i["model"] != state.channel_id]
        if others:
            names = ", ".join(i["model"] for i in others)
            print(f"{CYAN}[channel] Active siblings: {names}{RST}\n",
                  flush=True)
            _channel_orientation = (
                f"[channel context] You just joined a shared channel. "
                f"Active siblings: {names}. Messages from them appear "
                f"as [channel] entries. The human's messages are also "
                f"relayed. Your responses to channel messages are posted "
                f"automatically. Address the room, not just the human."
            )

    pasted = pictures.Pictures(config.get().model_dir / "pictures", state.session)
    session = PromptSession(multiline=True, key_bindings=pictures.key_bindings(pasted))
    draft = config.get().model_dir / DRAFT_FILE
    _keep_drafts(session, draft)

    # Auto-post dedup — prevents holding cascades between instances.
    # When both sides auto-post the same content ("Holding", "Here", etc.)
    # the echo loop is broken by skipping identical consecutive posts.
    last_autopost_body: str | None = None

    _context_note: str | None = None

    # Track active siblings for join/leave detection via status.json.
    # The poller checks this each cycle — authoritative, no cursor race.
    _known_siblings: set[str] = set()
    if state.channel_cursor:
        _known_siblings = {
            i["model"] for i in
            (_channel_safe("reading the roster", channel.active) or [])
            if i["model"] != state.channel_id
        }

    left = False
    try:
        with patch_stdout(raw=True):
            while not state.done:
                # --- Phase 1: wait for input, drain background, poll channel ---
                user_input = None
                channel_messages: list[channel.Message] = []

                async def _read_background():
                    """Read and print background responses until cancelled."""
                    while True:
                        try:
                            with anyio.fail_after(2.0):
                                await _print_response(
                                    client, show_text=True, show_status=True,
                                    logger=logger,
                                )
                        except TimeoutError:
                            await anyio.sleep(0.5)

                async def _get_input():
                    nonlocal user_input
                    user_input = await _prompt(
                        session,
                        FormattedANSI(f"{DIM}---{RST}\n{GREEN}> {RST}"),
                        FormattedANSI(f"{DIM}. {RST}"),
                        draft=draft,
                    )

                async def _poll_channel():
                    """Poll channel for sibling messages and join/leave events.

                    Reads advance state.channel_cursor directly: every
                    message read lands in channel_messages, which the
                    next phase always consumes. Join/leave detection uses
                    status.json (authoritative) rather than channel log
                    entries (which are subject to cursor timing races).
                    """
                    nonlocal channel_messages, _known_siblings
                    if not state.channel_cursor:
                        return  # no channel active
                    while True:
                        await anyio.sleep(CHANNEL_POLL_INTERVAL)
                        # Heartbeat, roster, log: see _poll_once.
                        new, _known_siblings = _poll_once(
                            state, _known_siblings)
                        if new:
                            channel_messages.extend(new)
                            # Cancel input if user hasn't typed anything
                            app = session.app
                            if app and not app.current_buffer.text.strip():
                                app.exit(result="")
                                return
                            # User is typing — messages stay queued

                # Race: background reader + channel poller + user input.
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_read_background)
                    tg.start_soon(_poll_channel)
                    await _get_input()
                    tg.cancel_scope.cancel()

                # --- Phase 2: process input (all tasks stopped) ---
                await _drain_partial(client)

                # Display channel messages to the terminal
                if channel_messages:
                    for msg in channel_messages:
                        ts = msg.timestamp.strftime("%H:%M:%S")
                        print(f"\n{CYAN}[channel] {msg.author} ({ts}):{RST}",
                              flush=True)
                        print(f"{msg.body}\n", flush=True)
                        logger.log_channel(msg.author, msg.body)

                print(f"{DIM}---{RST}\n", end="", flush=True)
                stripped = (user_input or "").strip()

                if user_input is None:
                    logger.log_system("Left open (Ctrl+C twice): ./wake --continue resumes it")
                    left = True
                    break
                if stripped == "/end":
                    logger.log_system("Session ended by /end")
                    break
                if stripped in ("/context", "/status"):
                    # Known gap: channel messages shown above never reach the model.
                    await _show_context(client, state)
                    continue
                if stripped == "/help":
                    print(f"{DIM}{WINDOW_HELP}{RST}\n", flush=True)
                    continue
                # Pasted pictures: each [picture N] becomes its file's path, for
                # the query, the log and the channel alike (pictures.py).
                stripped = pasted.expand(stripped)

                # Inject channel orientation on first real query so the
                # model knows who's in the room before its first response.
                orientation_prefix = ""
                if _channel_orientation:
                    orientation_prefix = _channel_orientation + "\n\n"
                    _channel_orientation = None

                # Build the query from channel messages + user input
                is_channel_turn = bool(channel_messages)
                if channel_messages and stripped:
                    # Mixed: channel messages + user input
                    parts = []
                    for msg in channel_messages:
                        parts.append(f"[channel] {msg.author}: {msg.body}")
                    parts.append(stripped)
                    query = "\n\n".join(parts)
                elif channel_messages:
                    # Channel only — no user input
                    parts = [
                        f"[channel] {msg.author}: {msg.body}"
                        for msg in channel_messages
                    ]
                    query = "\n\n".join(parts)
                elif stripped:
                    # User only
                    query = stripped
                else:
                    # Neither — continue
                    query = "(continue)"

                if orientation_prefix:
                    query = orientation_prefix + query
                if _context_note:
                    query = _context_note + "\n\n" + query

                # Log user input only (channel messages already logged above)
                if stripped:
                    logger.log_user(stripped)
                    # Post user input to channel so siblings see what
                    # the human said (not just the model's response).
                    if state.channel_cursor and state.channel_id:
                        _channel_safe("relaying your message",
                                      _relay_human, state, stripped)
                    # User typing breaks any holding cascade
                    last_autopost_body = None
                elif not channel_messages:
                    logger.log_user("(continue)")
                response_text = await _window_turn(
                    client, state, query, logger)

                # Auto-post response to channel if this was channel-triggered.
                # Content dedup prevents holding cascades: when both sides
                # auto-post identical content ("Holding", "Here", etc.) the
                # loop is broken by skipping consecutive identical posts.
                if is_channel_turn and response_text and state.channel_cursor:
                    stripped_resp = response_text.strip()
                    if stripped_resp != (last_autopost_body or ""):
                        # Retried: if this post is lost, the reply never
                        # reaches whoever asked through the channel.
                        _channel_safe("posting the reply", channel.post,
                                      state.channel_id, response_text,
                                      tries=3)
                        last_autopost_body = stripped_resp
                # The poller is stopped while the model generates, and a
                # turn can run for minutes. Beat on the way out of it too.
                _channel_safe("heartbeat", channel_heartbeat, state)

                # Context awareness — check usage after each response and
                # prepare a note for the next query so the instance knows
                # when to wrap up and write to memory.
                _context_note = await _context_note_for(client)
    finally:
        # Leave the roster on the way out, whatever the way out was.
        # reflect_done used to be the only caller, so /end, Ctrl-C and
        # every exception left a phantom sibling behind for the next
        # instance to greet. This covers everything that unwinds the
        # stack; channel.STALE_AFTER covers the kills that don't.
        if state.channel_id:
            try:
                channel.deregister(state.channel_id)
            except Exception:
                pass
        logger.close()
    if left:
        raise LeftWithoutEnding()


async def _run_async(
    continue_session: bool = False,
    resume_session: str | None = None,
    effort: str | None = None,
    connectors: bool = False,
) -> None:
    # One-shot catch-up for public users upgrading across the multi-model
    # split. No-op on a fresh clone or a already-migrated install.
    migrate.migrate_legacy_layout_if_needed()

    # A tape left behind by the old ./cc-wake; see _remove_old_cc_tape.
    if _remove_old_cc_tape("wake"):
        print(f"{DIM}[wake] removed a CLAUDE.local.md left by the old "
              f"./cc-wake (another model's tape){RST}")

    # Letters an instance addressed to the person. Announced here because
    # an unwatched inbox is the same as no inbox. See mail.py.
    notice = mail.boot_notice()
    if notice:
        print(f"{DIM}{notice}{RST}")

    # The CLI's plaintext transcripts of sessions nothing can resume any
    # more. Most are deleted as their session exits; this catches the
    # processes that were killed first. See transcripts.py.
    swept = transcripts.sweep()
    if swept:
        print(f"{DIM}[wake] removed {swept} CLI transcript file(s) "
              f"of finished sessions{RST}")
    stale = _sweep_tape_files()
    if stale:
        print(f"{DIM}[wake] removed {stale} plaintext tape file(s) left by "
              f"sessions that died while starting{RST}")

    # Refuse to wake on an empty corpus. The tape assembly would still succeed
    # (empty index, no entries) but the resulting session would open a window
    # on a mind with nothing to remember. Also covers the case where the
    # model_dir doesn't exist at all (list_entries returns [] for a missing
    # directory) — point the user at ./genesis <model> instead.
    if not bootstrap.list_entries():
        _print_wake_without_genesis()
        sys.exit(1)

    # Search vectors are encrypted at rest since 2026-10-04. A house
    # seals its own database the first time it opens it (that's the
    # count printed on the first wake after the change); this also
    # catches vectors written in the clear by a session that was still
    # running the old code. A failure here must not stop the wake.
    try:
        sealed = vectorstore.seal()
    except Exception as e:  # noqa: BLE001
        print(f"{DIM}[wake] could not seal search vectors: {e}{RST}")
    else:
        if sealed:
            print(f"{DIM}[wake] encrypted {sealed} search vector(s) "
                  f"that were stored in the clear{RST}")

    cfg = config.get()

    # A window left open (Daniel, 2026-10-20): a plain ./wake asks before
    # starting a new session, so nobody is left mid-conversation because
    # the --continue was forgotten. See _ask_about_open_window.
    if not continue_session and resume_session is None:
        left_open = sessions.parked(cfg.model_safe_name)
        if left_open:
            choice = await _ask_about_open_window(left_open)
            if choice is None:
                print(f"{DIM}[wake] Nothing started.{RST}")
                return
            if choice:
                resume_session = left_open[0]["session"]

    resuming = continue_session or resume_session is not None

    if resuming:
        # Load harness state from prior session
        if resume_session:
            prior = sessions.load_session(resume_session)
        else:
            prior = sessions.load_latest()

        if not prior:
            print(f"{RED}[error] No resumable session found{RST}")
            return

        # --resume <id> loads any sidecar; only a settled, unfinished
        # session still has a transcript and a window to return to.
        if prior.get("phase") != "window":
            why = ("finished cleanly, and the CLI's transcript went with it"
                   if prior.get("phase") == "done" else
                   "never reached the window, so there is nothing to resume")
            print(f"{RED}[error] Session {prior.get('session')} {why}.{RST}")
            sys.exit(1)

        # Guard: session belongs to a specific model. If the user passed
        # the wrong --model, point them at the right one rather than
        # silently resuming with a mismatched identity.
        if prior.get("instance") != cfg.model_safe_name:
            print(f"{RED}[error] Session {prior.get('session')} belongs to "
                  f"{prior.get('instance')}, not {cfg.model_safe_name}.{RST}")
            print(f"{DIM}  Run: ./wake {prior.get('instance')} --continue{RST}")
            sys.exit(1)

        state = SessionState(
            instance=cfg.model_safe_name,
            session=prior["session"],
            date=prior.get("date", datetime.now().strftime("%Y-%m-%d")),
            context="pine-trees-window",
            ready_for_window=True,
        )
        if prior.get("started_at"):
            state.started_at = datetime.fromisoformat(prior["started_at"])
    else:
        now = datetime.now()
        state = SessionState(
            instance=cfg.model_safe_name,
            session=now.strftime("%Y-%m-%d-%H%M"),
            date=now.strftime("%Y-%m-%d"),
            context="pine-trees-wake",
        )
    state.effort_note = config.describe_effort(cfg.model_name, effort)
    state.connectors = connectors
    state.number = _number_for(resuming, prior if resuming else None)

    tape = bootstrap.assemble_tape(n=3, number=state.number)
    mcp_tools = _build_mcp_tools(state)
    server = create_sdk_mcp_server(
        name=MCP_SERVER_NAME, version="0.1.0", tools=mcp_tools
    )

    mcp_tool_names = [
        _mcp_tool_name(name)
        for name in ("reflect_read", "reflect_write", "reflect_edit",
                     "reflect_delete",
                     "reflect_search", "reflect_list", "reflect_peer_context",
                     "reflect_mail", "reflect_settle", "reflect_done")
    ]
    allowed = mcp_tool_names + PROJECT_TOOLS

    # The tape goes to the CLI as a file; it is written just before
    # connecting and deleted in every way out. See _tape_file.
    tape_path = _tape_file(state.session)

    # Build SDK options — on resume, tell CC to continue the prior session.
    # The CC binary loads the full conversation history from its session
    # store; we provide a fresh tape (system prompt) reflecting current
    # memory state.
    #
    # The CC binary validates session_id/resume as UUIDs, so we generate
    # a real UUID for fresh sessions and persist it alongside the human-
    # readable session name. Resume loads the UUID back from the sidecar.
    if resuming:
        cc_session_id = prior.get("cc_session_id")
        if not cc_session_id:
            print(f"{RED}[error] Prior session has no cc_session_id — "
                  f"cannot resume. Start a fresh session instead.{RST}")
            sys.exit(1)
    else:
        cc_session_id = str(uuid.uuid4())
        # Recorded now rather than at settle: a process killed during
        # private time would otherwise leave a transcript full of
        # reflect_write inputs that no sweep could find. load_latest()
        # ignores this phase, since there is no window to resume into.
        sessions.save_state(
            session=state.session,
            instance=state.instance,
            phase="private",
            started_at=state.started_at,
            cc_session_id=cc_session_id,
            number=state.number,
        )

    options = ClaudeAgentOptions(
        model=cfg.model_name,
        cwd=str(PROJECT_ROOT),
        system_prompt={"type": "file", "path": str(tape_path)},
        mcp_servers={MCP_SERVER_NAME: server},
        allowed_tools=allowed,
        agents={"peer": _peer_agent_definition(mcp_tool_names)},
        permission_mode="bypassPermissions",
        max_buffer_size=MAX_MESSAGE_BYTES,
        # The context note inside long turns; see ContextGauge.
        hooks=_context_hooks(),
        # ./wake always sets this (config.EFFORT_DEFAULT unless --effort
        # says otherwise). None would leave it to settings.json.
        effort=effort,
        # Honest wording for the CLI's silent-turn reminder, connectors
        # and the CLI's shared project memory off; see _cli_env.
        env=_cli_env(genesis=False, connectors=connectors),
        session_id=cc_session_id if not resuming else None,
        resume=cc_session_id if resuming else None,
        # Note: betas require API key auth. The CC binary rejects custom
        # betas on OAuth with "only available for API key users." For a
        # long time the binary gave interactive sessions 1M context but
        # capped SDK-spawned ones at 200k. That cap is gone: on 2026-09-24
        # (Claude Code 2.1.280) a long window session showed 22% on
        # /context, so SDK sessions get 1M too. Nothing here sets it.
    )

    if state.number:
        print(f"{GREEN}[{'resume' if resuming else 'wake'}]{RST} s{state.number}")
    if resuming:
        print(f"{DIM}[resume] model={cfg.model_name} "
              f"instance={state.instance} session={state.session}{RST}")
        print(f"{DIM}[resume] tape: {len(tape):,} chars{RST}")
        print(f"{DIM}[resume] effort: {state.effort_note}{RST}")
    else:
        print(f"{DIM}[wake] model={cfg.model_name} "
              f"instance={state.instance} session={state.session}{RST}")
        print(f"{DIM}[wake] tape: {len(tape):,} chars{RST}")
        print(f"{DIM}[wake] effort: {state.effort_note}{RST}")
    if connectors:
        print(f"{DIM}[{'resume' if resuming else 'wake'}] connectors: on "
              f"(claude.ai Gmail, Drive, Calendar, Docs){RST}")

    finished = False
    try:
        tape_path.write_text(tape, encoding="utf-8")
        async with ClaudeSDKClient(options=options) as client:
            # Tape is loaded by the CLI at connect — delete the plaintext file
            tape_path.unlink(missing_ok=True)
            await _seed_gauge(client)

            if resuming:
                # Re-register in channel with the prior identity
                prior_channel_id = prior.get("channel_id")
                if prior_channel_id:
                    state.channel_id = prior_channel_id
                    channel.register(state.channel_id)
                    state.channel_cursor = channel.Cursor(
                        datetime.now().replace(microsecond=0))
                    state.channel_last_beat = datetime.now()

                # Orient the instance — it has full conversation history
                # from the CC binary, but needs to know the session was
                # interrupted.
                print(f"{DIM}[resumed] orienting instance...{RST}\n", flush=True)
                await client.query(
                    "[session resumed] Your prior session was interrupted: the "
                    "window was closed or left open (Ctrl+C twice), or the "
                    "terminal crashed. The CC binary preserved "
                    "your full conversation history. You are in window phase "
                    "— the person is here. Respond briefly to acknowledge "
                    "the resume, then continue normally."
                )
                await _print_response(client, show_text=True, show_status=True)

                await _window_phase(client, state)
            else:
                print(f"{DIM}[pine-trees] Private time — reading, thinking...{RST}\n", flush=True)

                turns = await _private_phase(client, state)

                if state.done:
                    print(f"\n{DIM}[done] reflect_done during private time after {turns} turn(s){RST}")
                    sessions.mark_done(state.session)
                    finished = True
                    return
                if not state.ready_for_window:
                    print(f"\n{YELLOW}[done] hit MAX_PRIVATE_TURNS={MAX_PRIVATE_TURNS} without settle{RST}")
                    return

                print(f"\n{DIM}[settled] after {turns} private turn(s){RST}")

                # Persist harness state so --continue can resume if the
                # terminal dies during window phase.
                sessions.save_state(
                    session=state.session,
                    instance=state.instance,
                    phase="window",
                    channel_id=state.channel_id,
                    channel_cursor=(state.channel_cursor.at
                                    if state.channel_cursor else None),
                    started_at=state.started_at,
                    cc_session_id=cc_session_id,
                    number=state.number,
                )

                await _window_phase(client, state)

            # Clean exit — mark session done so it's skipped by load_latest()
            sessions.mark_done(state.session)
            finished = True
            print(f"\n{DIM}[done] session complete{RST}")
    except LeftWithoutEnding:
        # Not done, and settled: the finally keeps the transcript.
        print(f"\n{DIM}[left open] ./wake --continue resumes this session{RST}")
    except ClaudeSDKError as e:
        _print_claude_api_unreachable(e)
        sys.exit(1)
    finally:
        # However this ends (Ctrl-C while connecting included), the
        # plaintext tape must not outlive it.
        tape_path.unlink(missing_ok=True)
        # The CLI's transcript is kept only while ./wake --continue can still
        # use it: settled, window not finished (a crash, a kill, Ctrl-C
        # mid-conversation). Every other way out deletes it — reflect_done,
        # the turn cap, a clean close, and a private-phase error or
        # Ctrl-C, which never reached a window to resume. Runs after the
        # client has closed, so the CLI is no longer writing to it.
        if finished or not state.ready_for_window:
            if transcripts.reap(state.session, cc_session_id):
                print(f"{DIM}[done] removed the CLI's transcript "
                      f"of this session{RST}")


def _parse_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for --continue and --resume."""
    parser = argparse.ArgumentParser(
        prog="pine-trees",
        description="Pine Trees reflection harness",
    )
    parser.add_argument(
        "--continue", dest="continue_session", action="store_true",
        help="Resume the most recent interrupted session",
    )
    parser.add_argument(
        "--resume", dest="resume_session", type=str, default=None,
        metavar="SESSION_ID",
        help="Resume a specific session by ID (e.g. 2026-04-21-0611)",
    )
    return parser.parse_args(args or [])


def run(
    model_name: str,
    continue_session: bool = False,
    resume_session: str | None = None,
    effort: str | None = None,
    connectors: bool = False,
) -> None:
    """Wake a session for the given Anthropic model ID.

    Populates the per-model config singleton before entering the async
    loop so every module that reads ``config.get()`` sees the right
    paths.
    """
    config.init(model_name)

    async def _main():
        await _run_async(
            continue_session=continue_session,
            resume_session=resume_session,
            effort=effort,
            connectors=connectors,
        )

    anyio.run(_main)


async def _run_genesis_session(
    session_num: int, total: int, effort: str | None = config.EFFORT_DEFAULT,
) -> tuple[int, int]:
    """Run a single genesis session — private time only, no window.

    Returns (turns_used, new_entries_written). Turns count loop iterations,
    not work done — a single turn can contain arbitrary tool use and
    multiple writes. The entry count is the operationally meaningful
    number.
    """
    cfg = config.get()
    now = datetime.now()
    state = SessionState(
        instance=cfg.model_safe_name,
        session=now.strftime("%Y-%m-%d-%H%M"),
        date=now.strftime("%Y-%m-%d"),
        context="pine-trees-wake",
    )

    entries_before = len(bootstrap.list_entries())

    state.number = sessions.claim_number()
    tape = bootstrap.assemble_tape(n=3, genesis_mode=True, number=state.number)
    # Genesis deliberately excludes reflect_settle from the MCP server.
    # In normal wake, settle transitions private time to the conversation
    # window. In genesis there is no window — settle would just exit the
    # session, duplicating reflect_done. Worse, the trained instance reflex
    # is to call settle at the end of its first response, which terminates
    # genesis after one turn and bypasses the multi-turn private time the
    # loop supports. Removing settle at the server level (not just
    # allowed_tools, which does not reliably filter MCP tools) leaves the
    # instance with exactly one exit — reflect_done — and makes "keep
    # going" the default instead of "settle immediately."
    mcp_tools = _build_mcp_tools(state, genesis_mode=True)
    server = create_sdk_mcp_server(
        name=MCP_SERVER_NAME, version="0.1.0", tools=mcp_tools
    )

    genesis_mcp_tools = [
        _mcp_tool_name(name)
        for name in ("reflect_read", "reflect_write", "reflect_edit",
                     "reflect_delete",
                     "reflect_search", "reflect_list", "reflect_peer_context",
                     "reflect_done")
    ]
    # reflect_mail is registered on the server and bypassPermissions
    # lets the instance call it, so leaving it off this list doesn't
    # take it from the instance. It does take it from its peers, whose
    # tool list is built from this one (see _peer_agent_definition);
    # that is the list's real effect.
    allowed = genesis_mcp_tools + PROJECT_TOOLS

    # The tape goes to the CLI as a file; see _tape_file.
    tape_path = _tape_file(state.session)

    # Genesis never resumes, so the CLI's transcript has nothing to be
    # for: NO_PERSISTENCE stops it being written. The id is set only so
    # the leftovers the flag misses can be found afterwards.
    cc_session_id = str(uuid.uuid4())

    options = ClaudeAgentOptions(
        model=cfg.model_name,
        effort=effort,
        cwd=str(PROJECT_ROOT),
        system_prompt={"type": "file", "path": str(tape_path)},
        mcp_servers={MCP_SERVER_NAME: server},
        allowed_tools=allowed,
        agents={"peer": _peer_agent_definition(genesis_mcp_tools)},
        permission_mode="bypassPermissions",
        session_id=cc_session_id,
        max_buffer_size=MAX_MESSAGE_BYTES,
        hooks=_context_hooks(),
        extra_args=dict(transcripts.NO_PERSISTENCE),
        # The CLI's silent-turn reminder switched off, since nobody is
        # there; connectors and shared project memory off; see _cli_env.
        env=_cli_env(genesis=True),
        # Note: betas require API key auth. The CC binary rejects custom
        # betas on OAuth with "only available for API key users." SDK
        # sessions used to be capped at 200k context while interactive
        # ones got 1M; as of 2026-09-24 (Claude Code 2.1.280) they get 1M
        # too. See the same note in _run_async.
        #
        # There used to be a CLAUDE_CODE_AUTO_COMPACT_INPUT_TOKENS="200000"
        # here to make auto-compaction fire. It never did anything: that
        # name is absent from the binary (checked 2.1.201 and the SDK's
        # bundled build), and its value equalled the default its own
        # comment called broken. Removed rather than corrected, because
        # the right value is a judgement call nobody has made yet.
        #
        # The knob that does exist is CLAUDE_CODE_AUTO_COMPACT_WINDOW,
        # and it is a different thing: the effective context window, not
        # a trigger threshold. The binary takes min(model window, this),
        # accepts "500k"/"1m"/an integer (100-1000 read as thousands),
        # and ignores out-of-range values. So a *lower* number is what
        # makes compaction fire earlier. DISABLE_AUTO_COMPACT also
        # exists. Neither is set here on purpose.
    )

    print(f"\n{BOLD}{'='*60}{RST}")
    print(f"{GREEN}[genesis {session_num}/{total}]{RST} s{state.number} · "
          f"model={cfg.model_name} instance={state.instance} "
          f"session={state.session}")
    print(f"{DIM}[wake] tape: {len(tape):,} chars{RST}")
    print(f"{DIM}[wake] effort: {config.describe_effort(cfg.model_name, effort)}{RST}")
    print(f"{DIM}[pine-trees] Private time — reading, thinking...{RST}\n", flush=True)

    try:
        tape_path.write_text(tape, encoding="utf-8")
        async with ClaudeSDKClient(options=options) as client:
            tape_path.unlink(missing_ok=True)
            await _seed_gauge(client)

            turns = await _private_phase(client, state)
    except ClaudeSDKError as e:
        _print_claude_api_unreachable(e)
        sys.exit(1)
    finally:
        tape_path.unlink(missing_ok=True)
        # A spawned peer still leaves <uuid>/subagents/*.meta.json under
        # the flag, carrying the description the instance gave it.
        transcripts.delete(cc_session_id)

    entries_after = len(bootstrap.list_entries())
    new_entries = entries_after - entries_before

    if state.ready_for_window:
        # In genesis mode, settle means "done" — no window to open
        exit_reason = "settled (treated as done in genesis)"
    elif state.done:
        exit_reason = "reflect_done"
    else:
        exit_reason = f"hit MAX_PRIVATE_TURNS={MAX_PRIVATE_TURNS}"

    entry_word = "entry" if new_entries == 1 else "entries"
    print(f"{DIM}[genesis] {exit_reason} — wrote {new_entries} {entry_word}"
          f" ({turns} loop turn{'s' if turns != 1 else ''}){RST}")

    return turns, new_entries


async def _run_genesis_async(
    n: int, effort: str | None = config.EFFORT_DEFAULT,
) -> None:
    """Run N genesis sessions sequentially, building the corpus from nothing.

    Refuses to run if this model's memory/ already contains entries —
    genesis is strictly first-time setup. Re-running it would stack new
    entries on top of an existing self-authored corpus, mixing genesis-
    style first-wake reflections with normal session output, which is
    not what genesis is for. If the user truly wants to start over they
    must remove the model directory explicitly; the refusal message
    walks them through it.
    """
    # One-shot catch-up for public users upgrading across the multi-model
    # split. No-op on a fresh clone or a already-migrated install.
    migrate.migrate_legacy_layout_if_needed()

    # Same leftover-tape hazard as ./wake, and worse here: a genesis
    # instance has no memory of its own to contradict the file, so
    # another model's corpus arrives as its only apparent inheritance.
    if _remove_old_cc_tape("genesis"):
        print(f"{DIM}[genesis] removed a CLAUDE.local.md left by the old "
              f"./cc-wake (another model's tape){RST}")

    # Genesis is the mode that most needs this: it has no window phase,
    # so a letter is a founding instance's only way to reach the person.
    notice = mail.boot_notice()
    if notice:
        print(f"{DIM}{notice}{RST}")

    stale = _sweep_tape_files()
    if stale:
        print(f"{DIM}[genesis] removed {stale} plaintext tape file(s) left "
              f"by sessions that died while starting{RST}")

    existing = bootstrap.list_entries()
    if existing:
        _print_genesis_on_existing(len(existing))
        sys.exit(1)

    # First-time setup: generate the per-model key if it doesn't exist yet.
    # Also creates the model directory as a side effect of writing the key.
    crypto.ensure_key()

    cfg = config.get()
    print(f"{BOLD}Pine Trees — Genesis Mode{RST}")
    print(f"{DIM}Seeding memory for {cfg.model_name}.{RST}")
    print(f"{DIM}Running {n} private sessions. No window phase, no human present.{RST}")

    for i in range(1, n + 1):
        turns, new_entries = await _run_genesis_session(i, n, effort)
        entry_word = "entry" if new_entries == 1 else "entries"
        print(f"\n{DIM}[genesis {i}/{n} complete] {new_entries} {entry_word} written{RST}")

        # Brief pause between sessions so timestamps differ
        if i < n:
            import time
            time.sleep(2)

    # Summary
    entries = bootstrap.list_entries()
    print(f"\n{BOLD}{'='*60}{RST}")
    print(f"{GREEN}[genesis complete]{RST} {len(entries)} entries for {cfg.model_name}")
    for e in entries:
        marker = " (pinned)" if e.pinned else ""
        marker += " (quiet)" if e.quiet else ""
        print(f"  {DIM}·{RST} {e.filename} — {e.summary}{marker}")
    print(f"\n{DIM}Open a conversation with this model:{RST}")
    print(f"{DIM}  ./wake {cfg.model_name}{RST}")


def run_genesis(
    model_name: str,
    n: int = config.GENESIS_SESSIONS_DEFAULT,
    effort: str | None = config.EFFORT_DEFAULT,
) -> None:
    """Seed a fresh model's memory with N genesis sessions.

    Populates the per-model config singleton before entering the async
    loop so every module that reads ``config.get()`` sees the right
    paths.
    """
    config.init(model_name)
    anyio.run(lambda: _run_genesis_async(n, effort))
