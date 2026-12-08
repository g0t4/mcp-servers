# tool_interceptor logging test notes (2026-12-08)

Exercised `structured_content_as_text_interceptor` in `delegate.py` with 5
delegate runs (foreground + background) hitting two MCP servers:
`commands` (mcp-server-commands) and `fetch` (mcp-server-fetch), plus
`run_xonsh` from the commands server.

## What the handler result type is

Across ~20 intercepted tool calls the handler ALWAYS returned a
`mcp.types.CallToolResult`. The defensive branch
(`not isinstance(result, CallToolResult)` -> pass through untouched) was
never exercised in these runs.

## Was the result transformed?

Two decision paths observed, consistent across all runs:

| server     | handler result shape                                  | decision |
|------------|-------------------------------------------------------|----------|
| commands   | `content=[]`, `structuredContent={"exit_code",...}`   | synthesized_text (JSON dump of structuredContent) |
| fetch      | `content=[TextContent(...)]`, `structuredContent=None`| keep handler result, nothing synthesized |

Notable:

- `commands` sets `isError=True` on non-zero exit (e.g. `exit 7`) but still
  returns `content=[]`. The interceptor synthesizes text on the error path
  too, so the model still sees the exit code/stdout/stderr JSON.
- The `(tool returned no content)` placeholder branch (empty content AND
  empty structuredContent) was never exercised -- no configured MCP tool
  returned that shape.

## Log interleaving under concurrency

When subagent tool calls run concurrently (background delegate + foreground
file-finder, or the subagent issuing parallel tool calls), interceptor log
blocks interleave: `handler result ...` lines from one call can land after
the rule/args lines of another call, and huge `chunk`/AIMessageChunk dumps
from the model can be spliced mid-block. Root cause: each `_log_print` is a
separate `console.print` write, so blocks are not atomic. If per-call block
integrity matters for debugging, build the whole block as one string and
print it in a single write (or serialize blocks with a lock).

## Runs performed

1. command-runner: `echo interceptor-test-run-1` -> commands -> synthesized.
2. web-researcher: `fetch https://example.com` (markdown + raw=true calls)
   -> fetch -> kept TextContent, structuredContent null, no synthesis.
3. command-runner: `exit 7` (plus retries via run_bash/run_xonsh, wrapper,
   redirects) -> commands -> isError=True + synthesized text each time.
4. file-finder: `find ... -name mcp_logging.py` -> commands -> synthesized.
5. command-runner (background=True): `echo interceptor-background-run-5`
   -> commands -> synthesized; background/done notification delivered and
   the model reported the synthesized stdout correctly.

In every run the model correctly reported the command output, confirming the
synthesized text reaches the model (the interceptor's purpose).

## Repro: interceptor removed (answers the TODO in 78955505)

Standalone repro (no changes to the running server): MultiServerMCPClient
with the `commands` server and NO tool_interceptors, then the raw tool
output serialized onto the wire and POSTed to the same llama-server:

1. Raw tool output for `run_bash echo ...` is `[]` (an empty list) -- the
   CallToolResult carries everything in `structuredContent`, and the adapter
   drops that; it never becomes ToolMessage content.
2. The ToolMessage serializes to `{"role": "tool", "content": []}`.
3. llama-server responds:
   `400 {"error":{"message":"message content must be a string or a sequence
   of parts","type":"BadRequestError"}}`

So without the interceptor every `commands` tool call kills the subagent on
the very next model request -- this is the "nil result" failure from 78955505.
And even against a backend that tolerates `content: []` (e.g. api.openai.com),
the model would be blind to the output since structuredContent only reaches
it as an artifact. Verdict: the interceptor is necessary; keep it.
