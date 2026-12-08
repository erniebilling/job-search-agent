from dataclasses import dataclass

from agents import (
    Agent,
    AsyncOpenAI,
    FunctionToolResult,
    ModelSettings,
    OpenAIChatCompletionsModel,
    RunContextWrapper,
    ToolsToFinalOutputResult,
    handoff,
    set_tracing_disabled,
)

from jobfit.config import (
    MAX_CONSECUTIVE_REPEAT_READ_BLOCKS,
    MAX_PAGE_READS,
    OLLAMA_BASE_URL,
    OLLAMA_MAX_RETRIES,
    OLLAMA_MODEL,
    OLLAMA_REPORT_MODEL,
    OLLAMA_TIMEOUT_SECONDS,
    REPORT_MAX_TOKENS,
)
from jobfit.context import JobFitRunContext
from jobfit.prompts import REPORT_AGENT_INSTRUCTIONS, SEARCH_AGENT_INSTRUCTIONS
from jobfit.tools import read_job_page, search_jobs

set_tracing_disabled(True)


def _build_model(model_name: str) -> OpenAIChatCompletionsModel:
    ollama_client = AsyncOpenAI(
        api_key="ollama",
        base_url=OLLAMA_BASE_URL,
        timeout=OLLAMA_TIMEOUT_SECONDS,
        max_retries=OLLAMA_MAX_RETRIES,
    )
    return OpenAIChatCompletionsModel(model=model_name, openai_client=ollama_client)


def _model_settings(max_tokens: int | None = None) -> ModelSettings:
    return ModelSettings(
        max_tokens=max_tokens,
        tool_choice="auto",
        parallel_tool_calls=True,
        # Greedy decoding for more consistent tool choices and report
        # structure run to run. A fixed seed removes the remaining
        # nondeterminism from multi-threaded CPU float reduction order.
        temperature=0,
        # Qwen3.5 is a thinking model: without this it burns its whole
        # completion budget on reasoning_content and can return empty
        # content once a turn's prompt is long enough (confirmed via
        # direct llama-server test, and reproduced in a real run where the
        # final report turn came back empty after all tool calls succeeded).
        extra_body={"chat_template_kwargs": {"enable_thinking": False}, "seed": 42},
    )


def _handoff_to_report_enabled(ctx: RunContextWrapper[JobFitRunContext], agent) -> bool:
    """The handoff becomes available as soon as at least one page has been
    read (so a model that already has good results is not forced to burn its
    whole search/read budget first), and it becomes the only thing left to do
    once search_jobs and read_job_page are both capped, since those tools'
    own is_enabled checks remove them from the toolset at that point."""
    return ctx.context.read_call_count >= 1


# Returned as the search agent's final output when code, not the model, ends
# its turn; runner.run_jobfit_once then starts the report agent itself.
READING_DONE = "__jobfit_reading_done__"


def _reading_is_done(ctx: RunContextWrapper[JobFitRunContext]) -> bool:
    """Same conditions under which read_job_page is removed from the toolset
    (tools._read_job_page_enabled); search_jobs is removed at that point too."""
    return (
        ctx.context.read_call_count >= MAX_PAGE_READS
        or ctx.context.repeat_read_block_count >= MAX_CONSECUTIVE_REPEAT_READ_BLOCKS
    )


def _stop_once_reading_is_done(
    ctx: RunContextWrapper[JobFitRunContext], tool_results: list[FunctionToolResult]
) -> ToolsToFinalOutputResult:
    """Called after every batch of search agent tool calls. Once reading is
    done, the handoff is the only thing the search agent can still do, but
    letting the model make it cost a full turn: in a real run (2026-12-07) the
    4B search model read all 15.9k tokens of page text, 15 minutes on this
    hardware, only to output a 20-token handoff call, and then the report
    model read the same pages again. It also read them with an empty prompt
    cache, because removing the capped tools changes the tool definitions at
    the top of the prompt. Ending the turn here skips all of that."""
    if _reading_is_done(ctx):
        return ToolsToFinalOutputResult(is_final_output=True, final_output=READING_DONE)
    return ToolsToFinalOutputResult(is_final_output=False)


@dataclass
class JobFitAgents:
    search: Agent[JobFitRunContext]
    report: Agent[JobFitRunContext]


def build_agents() -> JobFitAgents:
    """Two agents in a handoff chain instead of one model doing everything.
    search_agent (OLLAMA_MODEL) makes many small turns choosing search
    queries and urls, where a slower but more careful model pays off.
    report_agent (OLLAMA_REPORT_MODEL) makes one large generation over the
    full accumulated context, the single most expensive turn in the run,
    where raw throughput matters more. Defaults to the same model for both
    if OLLAMA_REPORT_MODEL is unset, preserving single-model behavior.

    The search agent can still hand off by itself once it has read a page
    and judges it has enough. When it uses up its reads instead, code ends
    its turn (_stop_once_reading_is_done) and the runner starts the report
    agent directly, so the search model never reads the page text."""
    report_agent = Agent(
        name="JobFit AI Report Writer",
        model=_build_model(OLLAMA_REPORT_MODEL),
        model_settings=_model_settings(max_tokens=REPORT_MAX_TOKENS),
        tools=[],
        instructions=REPORT_AGENT_INSTRUCTIONS,
    )
    search_agent = Agent(
        name="JobFit AI Search Agent",
        model=_build_model(OLLAMA_MODEL),
        model_settings=_model_settings(),
        tools=[search_jobs, read_job_page],
        handoffs=[handoff(report_agent, is_enabled=_handoff_to_report_enabled)],
        tool_use_behavior=_stop_once_reading_is_done,
        instructions=SEARCH_AGENT_INSTRUCTIONS,
    )
    return JobFitAgents(search=search_agent, report=report_agent)
