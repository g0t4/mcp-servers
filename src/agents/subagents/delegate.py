from asyncio import CancelledError
import asyncio
import json
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import UUID, uuid4
from langchain.agents import create_agent
from langchain.agents.middleware import SummarizationMiddleware
from rich.panel import Panel
from rich.markup import escape
from typing import Callable, Awaitable, Any

from subagents.mcp_logging import LogContext

_log = LogContext("subagents")
console = _log.console
_traces_dir = _log.traces_dir

# console.print('env', os.environ)

# might be helpful within your agent's tooling:
# import markdownify
# import readabilipy.simple_json

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain.tools import tool
from langchain_llama_server import ChatLlamaServer
from langchain_openai_compatible import ChatOpenAICompatible
from langgraph.checkpoint.memory import InMemorySaver
from mcp.types import CallToolResult, TextContent, Tool
from deepagents.backends import LocalShellBackend
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.interceptors import MCPToolCallRequest, MCPToolCallResult

DELEGATE_TOOL_NAME = "delegate"
DELEGATE_STATUS_TOOL_NAME = "delegate_status"
DELEGATE_STOP_TOOL_NAME = "delegate_stop"
UPDATE_MY_STATUS_TOOL_NAME = "update_my_status"

DELEGATE_TYPES = "assistant, web-researcher, command-runner, file-finder, test-finder"
# TODO add descriptions of the capabilities (briefly) or just let the name indicate that?
# TODO any desire to restrict tools for subagents so they cannot be used for other purposes? for now I will give out the same tools until it causes issues.

DEFAULT_RECURSION_LIMIT = 200

RECURSION_LIMIT_DESC = ("LangChain's max messages for the subagent before stopping. Each subagent tool call "
                       "produces 2 messages (input + output). Leave unset unless the task needs more or "
                       "fewer than the default (200).")

# Summarization keeps long-running subagents within the model's context window:
# once the conversation passes the trigger, older history is replaced by a
# summary and only the most recent messages are kept. Override the env vars to
# test with low values (e.g. trigger=600, keep=200 tokens).
DEFAULT_SUMMARIZATION_TRIGGER_TOKENS = 160_000
DEFAULT_SUMMARIZATION_KEEP_TOKENS = 24_000


def _log_print(label: str, text: str) -> None:
    """Print one labeled log line, escaping dynamic text so rich leaves it alone."""
    console.print(f"{escape(label)}: {escape(text)}")


def _truncate(text: str, limit: int = 2000) -> str:
    """Clip text for log output, noting how much was dropped."""
    is_truncated = len(text) > limit
    if is_truncated:
        dropped = len(text) - limit
        return f"{text[:limit]}... [truncated {dropped} chars]"
    return text


def _json_text(value: Any) -> str:
    """Best-effort JSON rendering for log output (never raises)."""
    try:
        return json.dumps(value, default=str)
    except Exception as error:  # noqa: BLE001 - logging must never break the call
        return f"<json.dumps failed: {error!r}>"


async def structured_content_as_text_interceptor(
    request: MCPToolCallRequest,
    handler: Callable[[MCPToolCallRequest], Awaitable[MCPToolCallResult]],
) -> MCPToolCallResult:
    """Ensure every tool result gives the model text it can actually see.

    Some MCP servers (e.g. mcp-server-commands) return content=[] and put
    everything into structuredContent. Two problems follow:

    1. ToolMessage(content=[]) serializes to "content": [], which llama-server
       rejects with 400 "message content must be a string or a sequence of
       parts" -- failing the subagent mid-run.
    2. structuredContent reaches the model only as a tool *artifact*, never in
       the prompt, so the subagent would be blind to the actual output.

    So synthesize a text block (JSON dump of structuredContent, or a minimal
    placeholder when there is nothing at all) for the model to see.
    """
    console.rule(f"[bold]tool_interceptor[/bold] -> {request.name}")
    _log_print("server", request.server_name)
    _log_print("args", _truncate(_json_text(request.args)))

    result = await handler(request)

    if not isinstance(result, CallToolResult):
        _log_print("handler result type", f"{type(result).__name__} (not a CallToolResult) -> passing through untouched")
        _log_print("handler result repr", _truncate(repr(result)))
        return result  # ToolMessage/Command results carry their own content

    is_error = result.isError
    content_repr = _truncate(repr(result.content))
    structured_content_json = _truncate(_json_text(result.structuredContent))
    _log_print("handler result isError", str(is_error))
    _log_print("handler result content", content_repr)
    _log_print("handler result structuredContent", structured_content_json)

    if result.content:
        _log_print("decision", "keep handler result -- content already present, nothing synthesized")
        return result
    if result.structuredContent is not None:
        synthesized_text = json.dumps(result.structuredContent, default=str)
    else:
        synthesized_text = f"(tool '{request.name}' returned no content)"

    _log_print("decision synthesized_text", _truncate(synthesized_text))
    result.content = [TextContent(type="text", text=synthesized_text)]
    return result

DELEGATE_TOOL = Tool(name=DELEGATE_TOOL_NAME,
                     description="Delegate to a subagent to perform relevent tasks and summarize findings.",
                     inputSchema={
                         'properties': {
                             'description': {
                                 'description': 'describe the task for the agent to perform',
                                 'type': 'string'
                             },
                             'agent_type': {
                                 'description': 'which subagent profile to use, options: ' + DELEGATE_TYPES,
                                 'type': 'string',
                             },
                             'recursion_limit': {
                                 'description': RECURSION_LIMIT_DESC,
                                 'type': 'integer',
                             },
                             'background': {
                                 'description': 'If true, run the subagent in the background and return '
                                                'immediately with a task_id. Use delegate_status to check '
                                                'completion and delegate_stop to kill it.',
                                 'type': 'boolean',
                                 'default': False,
                             }
                         },
                         'required': ['description'],
                         'type': 'object'
                     })

DELEGATE_STATUS_TOOL = Tool(
    name=DELEGATE_STATUS_TOOL_NAME,
    description=("Check the status of a background subagent started via delegate with background=True. "
                 "Returns whether the agent is done, and if it is done, the agent's output (or error)."),
    inputSchema={
        'properties': {
            'task_id': {
                'description': 'The identifier returned by delegate when started in the background.',
                'type': 'string',
            },
        },
        'required': ['task_id'],
        'type': 'object',
    },
)

DELEGATE_STOP_TOOL = Tool(
    name=DELEGATE_STOP_TOOL_NAME,
    description=("Stop/kill a background subagent started via delegate with background=True. "
                 "The agent is cancelled and removed from the registry."),
    inputSchema={
        'properties': {
            'task_id': {
                'description': 'The identifier returned by delegate when started in the background.',
                'type': 'string',
            },
        },
        'required': ['task_id'],
        'type': 'object',
    },
)


@dataclass
class BackgroundAgent:
    """Holds state for a subagent running in the background."""
    task_id: str
    agent_type: str | None
    description: str
    task: asyncio.Task = field(init=False, default=None)  # type: ignore[assignment]
    done: bool = False
    result: str | None = None
    error: str | None = None
    status: str | None = None


_background_agents: dict[str, BackgroundAgent] = {}
_current_background_agent: ContextVar[BackgroundAgent | None] = ContextVar(
    "current_background_agent", default=None
)

async def setup_agent():
    global agent, client, tools, model  # FYI need agent aside from GC issues
    client = MultiServerMCPClient({
        "fetch": {
            # I like my mods to fetch so just use it!
            #  also might feel "wrong" that I already have fetch in ask-openai.nvim... but that's for supervisor! this makes fetch avail for subagents to go crazy and then report back a concise response
            "transport": "stdio",
            "command": "uv",
            "args": [
                "run",
                "--directory",
                os.environ["HOME"] + "/repos/github/g0t4/mcp-servers/src/fetch",
                # DO not run official pypi version as it has a STUPID robots.txt check ON EVERY GODDAMN FETCH ... 2 calls per plus it shits a brick if someone sez no your agent no my special site
                "mcp-server-fetch",
            ],
        },
        "commands": {
            "transport": "stdio",
            "command": "uv",
            "args": [
                "run",
                "--directory",
                os.environ["HOME"] + "/repos/github/g0t4/mcp-server-commands/src/mcp_server_commands",
                "mcp-server-commands",
                "--workdir",
                os.getcwd(),
                # "--verbose", # optional to dump extra logging details
            ],
        },
        # Perception tools (screencap + locate_anything) so a vision-capable
        # subagent model can actually SEE the screen, not just get a file path.
        "perception": {
            "transport": "stdio",
            "command": "uv",
            "args": [
                "run",
                "--directory",
                os.environ["HOME"] + "/repos/github/g0t4/mcp-servers/src/agents",
                "-m",
                "subagents.perception_server",
            ]
        }
    }, 
    # TODO! verify this tool interceptor is necessary
    # ask qwen to remove this interceptor, reproduce the nil result error and then add it back if justified
    tool_interceptors=[structured_content_as_text_interceptor])
    mcp_tools = await client.get_tools()
    # console.print("mcp_tools", mcp_tools)
    tools = mcp_tools + [update_my_status_tool]  # PRN extend beyond just MCP

    # build21:8017 (inkling-2-mini, fast and good at this stuff)
    model = ChatOpenAICompatible(base_url="http://build21.lan:8017/v1", api_key="foo", model="")
    agent = create_agent(
        model,
        checkpointer=InMemorySaver(),
        middleware=[
            SummarizationMiddleware(
                model=model,
                trigger=("tokens", int(os.environ.get("SUBAGENT_SUMMARIZATION_TRIGGER_TOKENS", DEFAULT_SUMMARIZATION_TRIGGER_TOKENS))),
                keep=("tokens", int(os.environ.get("SUBAGENT_SUMMARIZATION_KEEP_TOKENS", DEFAULT_SUMMARIZATION_KEEP_TOKENS))),
            ),
        ],
        # TODO how about limit dir to CWD only? Or pass a dir as an argument in main()
        tools=tools,
    )

async def delegate_tool(
    description: str,
    agent_type: str | None,
    recursion_limit: int = DEFAULT_RECURSION_LIMIT,
    on_tool_start: Callable[[str, dict, int], Awaitable[None]] | None = None,
    background: bool = False,
    on_background_done: Callable[[str | None, str | None, int | None], Awaitable[None]] | None = None,
):
    """
    Delegate to a subagent to perform a task and summarize findings.

    Args:
        description: The task description to delegate.
        agent_type: Which subagent profile to use.
        recursion_limit: Maximum tool call steps before stopping (default: 200).
        on_tool_start: Optional async callback invoked for each tool start event.
                       Signature: (tool_name: str, tool_args: dict, tool_start_count: int) -> None
        on_background_done: Optional async callback invoked when a background subagent
                            completes. Signature: (result: str | None, error: str | None) -> None
        background: If True, run the subagent in the background and return immediately
                    with a task_id. Use delegate_status to check completion and
                    delegate_stop to kill it.
    """

    async def _inner_delegate_tool(
        desc: str,
        a_type: str | None,
        r_limit: int,
        tool_start_cb: Callable[[str, dict, int], Awaitable[None]] | None,
    ) -> list[TextContent]:
        console.print(Panel("START", style="bold green"), highlight=True)

        # Generate a unique trace file per subagent run
        trace_id = uuid4().hex[:12]
        timestamp = asyncio.get_event_loop().time()
        trace_file = _traces_dir / f"{timestamp:.6f}-{trace_id}.json"

        # Initialize trace with metadata
        trace_data: dict[str, Any] = {
            "trace_id": trace_id,
            "timestamp": timestamp,
            "agent_type": a_type,
            "recursion_limit": r_limit,
            "description": description,
            "events": [],
        }

        # Track AI response chunks for final output
        last_ai_content = ""
        last_ai_reasoning = ""
        tool_start_count = 0
        current_ai_messages: list[dict[str, Any]] = []

        def _write_trace_event(event: dict[str, Any]) -> None:
            """Append an event to the trace file immediately."""
            trace_data["events"].append(event)
            with open(trace_file, "a") as f:
                f.write(json.dumps(event, default=str) + "\n")

        # Each run gets its own checkpoint thread. The InMemorySaver checkpointer
        # is shared across every delegate call in this process, and thread_id=None
        # collapses them onto ONE thread: a failed run's half-written history
        # (e.g. a tool message the model server rejected) would poison every
        # later delegate call until the server restarts. trace_id is already
        # unique per run, so it doubles as the thread key (aget_state reads it back).
        config: RunnableConfig = {"recursion_limit": r_limit, "configurable": {"thread_id": trace_id}}

        # Use HumanMessage objects for proper LangChain integration
        user_prompt = description + """\n\n## APPROACH
    You are acting in an official sub-agent capactity.
    The user expects you to try again if something fails. That means a different set of arguments to a tool. Or a different tool. Whatever can achieve the requested outcome.
    Do not just try one tool call and then stop with the result. Unless it is successful, then by all means stop there!
    """

        messages = [HumanMessage(content=user_prompt)]
        invoke_input = {"messages": messages}

        # Capture the initial user message in the trace
        _write_trace_event({
            "type": "user_message",
            "content": user_prompt,
        })

        # Run the agent with astream_events for clean event handling
        _agent_completed_successfully = False
        _event_loop_exception: Exception | None = None
        try:
            async for event in agent.astream_events(invoke_input, config=config, version="v2"):
                event_type = event.get("event", "")
                event_name = event.get("name", "")

                if event_type == "on_tool_start":
                    tool_start_count += 1
                    tool_name = event.get("name", "unknown")
                    tool_inputs = event.get("data", {}).get("input", {})

                    # Log tool start to agent.log (via rich console)
                    console.print(f"  [bold yellow]tool_start[/] [cyan]{tool_name}[/] [dim]args={tool_inputs}[/]")

                    # Write to trace
                    _write_trace_event({
                        "type": "tool_start",
                        "tool": tool_name,
                        "inputs": tool_inputs,
                        "step": tool_start_count,
                    })

                    # Invoke the progress callback if provided (passing the current count)
                    if tool_start_cb is not None:
                        try:
                            await tool_start_cb(tool_name, tool_inputs, tool_start_count)
                        except Exception:
                            pass  # best effort, don't break tool execution on callback errors

                elif event_type == "on_tool_end":
                    tool_name = event.get("name", "unknown")
                    tool_output = event.get("data", {}).get("output", None)
                    console.print(f"  [dim]tool_end[/] [cyan]{tool_name}[/] [gray]output_len={len(str(tool_output)) if tool_output else 0}[/]")

                    _write_trace_event({
                        "type": "tool_end",
                        "tool": tool_name,
                        "output": tool_output,
                        "step": tool_start_count,
                    })

                elif event_type == "on_tool_error":
                    tool_name = event.get("name", "unknown")
                    error = event.get("error", None)
                    console.print(f"  [bold red]tool_error[/] [cyan]{tool_name}[/] [red]{error}[/]")

                    _write_trace_event({
                        "type": "tool_error",
                        "tool": tool_name,
                        "error": str(error),
                        "step": tool_start_count,
                    })

                elif event_type == "on_chat_model_start":
                    # Track when the model begins generating
                    current_ai_messages.append({
                        "type": "ai_generation_start",
                        "model": event_name,
                    })
                    last_ai_content = ""
                    last_ai_reasoning = ""

                elif event_type == "on_chat_model_stream":
                    chunk = event.get("data", {}).get("chunk", None)
                    if chunk:
                        console.print("chunk", chunk)
                        if hasattr(chunk, 'content') and chunk.content:
                            last_ai_content += chunk.content
                        if hasattr(chunk, 'additional_kwargs'):
                            last_ai_reasoning += chunk.additional_kwargs.get('reasoning_content', '')
                        # FYI could accumulate reasoning per AI message... to see what drove tool call decisions
                    # AIMessageChunk(
                    #     content='',
                    #     additional_kwargs={'reasoning_content': ' a'},
                    #     response_metadata={'model_provider': 'llama_server'},
                    #     id='lc_run--019ecd5d-e866-7fc0-8c73-6be7e584082d',
                    #     tool_calls=[],
                    #     invalid_tool_calls=[],
                    #     tool_call_chunks=[]
                    # )

                elif event_type == "on_chat_model_end":
                    # Track AI generation completion
                    current_ai_messages.append({
                        "type": "ai_generation_end",
                        "model": event_name,
                        "content": last_ai_content or "",
                        "reasoning": last_ai_reasoning or "",
                    })
                    if current_ai_messages:
                        _write_trace_event({
                            "type": "ai_messages",
                            "messages": current_ai_messages,
                        })
                        current_ai_messages = []

            _agent_completed_successfully = True

        except Exception as error:
            _event_loop_exception = error
            raise

        finally:
            # Always finalize the trace, regardless of success/failure
            if _event_loop_exception is not None:
                final_status = "failed"
                error_message = str(_event_loop_exception)
            else:
                final_status = "success"
                error_message = ""

            _write_trace_event({
                "type": "agent_complete",
                "status": final_status,
                "total_tools_called": tool_start_count,
                "error": error_message if error_message else None,
            })

        console.print(Panel("DONE", style="bold green"), highlight=True)
        output = await agent.aget_state(config)

        # TODO! review all of this logic for what to return from delegate subagent...
        #  I added some good tracing but I might still want some failure edge cases
        #  TODO review my stream_messages python module from my course to see what else I might want to use...
        #  notably I might want to build a tree (esp if subagents can have subagents)... and render that at end (in finally block)
        #  and/or render it along the way too so I can monitor... that way things are organized as they make sense with parallelism 

        # TODO am I using messages or only streaming chunks accumulation (above)? I think the latter but I cannot recall all cases here
        out_messages = output.values.get("messages", [])
        last_message = out_messages[-1] if out_messages else None
        console.print(f"[dim]output[/] [gray]{output}[/]")
        console.print(f"[dim]final_ai_content[/] {last_ai_content}")
        console.print(f"[dim]last_message[/] {last_message}")

        # Return the accumulated AI response, or fall back to the last message content
        response_content = last_ai_content if last_ai_content else (last_message.content if last_message else "")
        # Drop this run's checkpoint thread so the shared InMemorySaver doesn't
        # grow without bound across delegate calls.
        await agent.checkpointer.adelete_thread(trace_id)
        return [TextContent(type="text", text=response_content)]

    if background:
        task_id = uuid4().hex
        bg = BackgroundAgent(
            task_id=task_id,
            agent_type=agent_type,
            description=description,
        )
        _background_agents[task_id] = bg

        async def _run_background() -> None:
            token = _current_background_agent.set(bg)
            try:
                content = await _inner_delegate_tool(description, agent_type, recursion_limit, on_tool_start)
                bg.result = content[0].text if content else ""
            except asyncio.CancelledError:
                bg.error = "cancelled"
                raise
            except Exception as error:
                bg.error = str(error)
                console.print(Panel(f"BACKGROUND ERROR: {error}", style="bold red"), highlight=True)
            finally:
                bg.done = True
                if on_background_done is not None:
                    try:
                        await on_background_done(bg.result, bg.error, None)
                    except Exception as e:
                        console.print("on_background_done failed", e)
                        # best effort, don't break background task on callback errors
                _current_background_agent.reset(token)

        bg.task = asyncio.create_task(_run_background())
        console.print(Panel(f"BACKGROUND STARTED: {task_id}", style="bold yellow"), highlight=True)
        return [TextContent(type="text", text=f"Background agent started with task_id: {task_id}")]

    try:
        return await _inner_delegate_tool(description, agent_type, recursion_limit, on_tool_start)
    except asyncio.CancelledError:
        # TODO cancel the request... need to implement astream_events most likely and cancel on start of next tool call?
        console.print(Panel("CancelledError caught in delegate_tool", style="bold red"), highlight=True)
        raise
    except Exception as error:
        console.print(Panel(f"ERROR: {error}", style="bold red"), highlight=True)
        raise


async def delegate_status_tool(task_id: str) -> list[TextContent]:
    """Check the status of a background subagent."""
    bg = _background_agents.get(task_id)
    if bg is None:
        raise ValueError(f"Unknown task_id: {task_id}")
    status_line = f"Status: {bg.status}" if bg.status else "Status: (none)"
    if not bg.done:
        return [TextContent(type="text", text=f"Agent {task_id} is still running.\n{status_line}")]
    if bg.error:
        return [TextContent(type="text", text=f"Agent {task_id} finished with error: {bg.error}\n{status_line}")]
    return [TextContent(type="text", text=f"Agent {task_id} is done.\n{status_line}\n\n{bg.result or ''}")]


async def delegate_stop_tool(task_id: str) -> list[TextContent]:
    """Stop/kill a background subagent."""
    bg = _background_agents.get(task_id)
    if bg is None:
        raise ValueError(f"Unknown task_id: {task_id}")
    if bg.task is not None and not bg.task.done():
        bg.task.cancel()
    del _background_agents[task_id]
    return [TextContent(type="text", text=f"Agent {task_id} stopped.")]


@tool(UPDATE_MY_STATUS_TOOL_NAME)
async def update_my_status_tool(status: str) -> str:
    """Update the current status message for this subagent. The master agent can read this via delegate_status. Call this to briefly summarize what you are currently doing."""
    bg = _current_background_agent.get()
    if bg is None:
        return "Not running in a background subagent context; status not recorded."
    bg.status = status
    return f"Status updated: {status}"

# (optionally add interrupt support for approvals) PRN... what if the supervisor does the approvals? IOTW... subagent asks for any sensitive tool call request and supervisor agent has to respond to approve it?
#  AiITL middleware ;) SITL (supervisor in the loop) middleware
