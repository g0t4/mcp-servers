from typing import Annotated, Tuple

import json
import os
import subprocess
import tempfile

import markdownify
import readabilipy.simple_json
from readabilipy.simple_json import (
    extract_text_blocks_as_plain_text,
    have_node,
    plain_content,
)
from readabilipy.utils import chdir
from mcp.shared.exceptions import McpError
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    ErrorData,
    GetPromptResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    TextContent,
    Tool,
    INVALID_PARAMS,
    INTERNAL_ERROR,
)
from pydantic import BaseModel, Field, AnyUrl


def _readability_input_json(html: str) -> dict | None:
    """Run Readability.js over ``html`` and return its parsed JSON output.

    Race-free replacement for the ``use_readability=True`` branch of
    ``readabilipy.simple_json.simple_json_from_html_string``: that code
    hardcodes ``<tempdir>/full.html`` and ``<tempdir>/article.json``, so
    concurrent extractions (the subagents harness runs one fetch server
    process per tool call) overwrite each other's files and Readability
    parses the *other* page -- returning one site's content for another
    site's URL. Unique per-call files fix the race.
    """
    jsdir = os.path.join(os.path.dirname(readabilipy.simple_json.__file__), "javascript")
    with tempfile.NamedTemporaryFile(mode="w", suffix=".html", delete=False) as html_file:
        html_file.write(html)
        html_path = html_file.name
    article_json_path = f"{html_path}.article.json"
    try:
        with chdir(jsdir):
            subprocess.check_call(["node", "ExtractArticle.js", "-i", html_path, "-o", article_json_path])
        with open(article_json_path) as f:
            return json.loads(f.read())
    finally:
        for path in (html_path, article_json_path):
            try:
                os.unlink(path)
            except OSError:
                pass


def _article_json(input_json: dict | None) -> dict:
    """Assemble readabilipy's article dict from Readability's JSON output."""
    article: dict[str, str | None] = {
        "title": None,
        "byline": None,
        "date": None,
        "content": None,
        "plain_content": None,
        "plain_text": None,
    }
    if not input_json:
        return article
    for field in ("title", "byline", "date"):
        value = input_json.get(field)
        if value:
            article[field] = value
    content = input_json.get("content")
    if content:
        article["content"] = content
        article["plain_content"] = plain_content(content, False, False)
        article["plain_text"] = extract_text_blocks_as_plain_text(article["plain_content"])
    return article


def extract_content_from_html(html: str) -> str:
    """Extract and convert HTML content to Markdown format.

    Args:
        html: Raw HTML content to process

    Returns:
        Simplified markdown version of the content
    """
    if have_node():
        ret = _article_json(_readability_input_json(html))
    else:
        # pure-Python path (no temp files, race-free by itself)
        ret = readabilipy.simple_json.simple_json_from_html_string(html, use_readability=False)
    if not ret["content"]:
        return "<error>Page failed to be simplified from HTML</error>"
    content = markdownify.markdownify(
        ret["content"],
        heading_style=markdownify.ATX,
    )
    return content


async def fetch_url(
    url: str, force_raw: bool = False, proxy_url: str | None = None
) -> Tuple[str, str]:
    """
    Fetch the URL and return the content in a form ready for the LLM, as well as a prefix string with status information.
    """
    from httpx import AsyncClient, HTTPError

    async with AsyncClient(proxy=proxy_url) as client:
        try:
            response = await client.get(
                url,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36" },
                timeout=30,
            )
        except HTTPError as e:
            raise McpError(ErrorData(code=INTERNAL_ERROR, message=f"Failed to fetch {url}: {e!r}"))
        if response.status_code >= 400:
            raise McpError(ErrorData(
                code=INTERNAL_ERROR,
                message=f"Failed to fetch {url} - status code {response.status_code}",
            ))

        page_raw = response.text

    content_type = response.headers.get("content-type", "")
    is_page_html = (
        "<html" in page_raw[:100] or "text/html" in content_type or not content_type
    )

    if is_page_html and not force_raw:
        return extract_content_from_html(page_raw), ""

    return (
        page_raw,
        f"Content type {content_type} cannot be simplified to markdown, but here is the raw content:\n",
    )


class Fetch(BaseModel):
    """Parameters for fetching a URL."""

    url: Annotated[AnyUrl, Field()]
    max_chars: Annotated[
        int,
        Field(
            default=50000, # 12K tokens worse case is FINE! stop making agent request tool call repeatedly (wastes time and hundreds of tokens) esp. NBD when I get my research subagent working! (langchain)
            description="Maximum number of characters to return.",
        ),
    ]
    start_index: Annotated[
        int,
        Field(
            default=0,
            description="Start at this character offset, useful if a previous fetch was truncated and more context is required.",
        ),
    ]
    raw: Annotated[
        bool,
        Field(
            default=False,
            description="HTML content without simplification.",
        ),
    ]


def create_server(proxy_url: str | None = None) -> Server:
    """Create a configured fetch MCP server.

    Args:
        proxy_url: Optional proxy URL to use for requests

    Returns:
        A configured Server instance with tools and prompts.
    """
    server = Server("mcp-fetch")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(name="fetch",
                 description="Fetch a URL and extract HTML contents as markdown",
                 inputSchema={
                     'properties': {
                         'url': {
                             'type': 'string'
                         },
                         'max_chars': {
                             'default': 50000,
                             'description': 'Maximum number of characters to return',
                             'type': 'integer'
                         },
                         'start_index': {
                             'default': 0,
                             'description': 'Start at this character offset, useful if a previous fetch was truncated and more context is required',
                             'type': 'integer'
                         },
                         'raw': {
                             'default': False,
                             'description': 'Do not convert HTML to markdown',
                             'type': 'boolean'
                         }
                     },
                     'required': ['url'],
                     'type': 'object'
                 })
        ]

    @server.list_prompts()
    async def list_prompts() -> list[Prompt]:
        return [
            Prompt(
                name="fetch",
                description="Fetch a URL and extract its contents as markdown",
                arguments=[
                    PromptArgument(
                        name="url", description="URL to fetch", required=True
                    )
                ],
            )
        ]

    @server.call_tool()
    async def call_tool(name, arguments: dict) -> list[TextContent]:
        try:
            args = Fetch(**arguments)
        except ValueError as e:
            raise McpError(ErrorData(code=INVALID_PARAMS, message=str(e)))

        url = str(args.url)
        if not url:
            raise McpError(ErrorData(code=INVALID_PARAMS, message="URL is required"))

        content, prefix = await fetch_url(
            url, force_raw=args.raw, proxy_url=proxy_url
        )
        original_length = len(content)
        if args.start_index >= original_length:
            content = "<error>No more content available.</error>"
        else:
            truncated_content = content[args.start_index : args.start_index + args.max_chars]
            if not truncated_content:
                content = "<error>No more content available.</error>"
            else:
                content = truncated_content
                actual_content_length = len(truncated_content)
                remaining_content = original_length - (args.start_index + actual_content_length)
                # Only add the prompt to continue fetching if there is still remaining content
                if actual_content_length == args.max_chars and remaining_content > 0:
                    next_start = args.start_index + actual_content_length
                    content += f"\n\n<error>Content truncated. Call the fetch tool with a start_index of {next_start} to get more content.</error>"
        return [TextContent(type="text", text=f"{prefix}Contents of {url}:\n{content}")]

    @server.get_prompt()
    async def get_prompt(name: str, arguments: dict | None) -> GetPromptResult:
        if not arguments or "url" not in arguments:
            raise McpError(ErrorData(code=INVALID_PARAMS, message="URL is required"))

        url = arguments["url"]

        try:
            content, prefix = await fetch_url(url, proxy_url=proxy_url)
            # TODO: after SDK bug is addressed, don't catch the exception
        except McpError as e:
            return GetPromptResult(
                description=f"Failed to fetch {url}",
                messages=[
                    PromptMessage(
                        role="user",
                        content=TextContent(type="text", text=str(e)),
                    )
                ],
            )
        return GetPromptResult(
            description=f"Contents of {url}",
            messages=[
                PromptMessage(
                    role="user", content=TextContent(type="text", text=prefix + content)
                )
            ],
        )

    return server


async def serve(
    proxy_url: str | None = None,
) -> None:
    """Run the fetch MCP server.

    Args:
        proxy_url: Optional proxy URL to use for requests
    """
    server = create_server(proxy_url)

    options = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, options, raise_exceptions=False)
