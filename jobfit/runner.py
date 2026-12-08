import datetime
import logging
import re

from agents import RunConfig, Runner

from jobfit.agent import READING_DONE, build_agents
from jobfit.config import MAX_AGENT_TURNS, REPORT_MAX_TOKENS
from jobfit.context import JobFitRunContext
from jobfit.prompts import RUN_PROMPT_TEMPLATE

log = logging.getLogger(__name__)

_FORCE_REPORT_MESSAGE = (
    "You did not write the report. Instead you wrote text that looks like a tool call, "
    "but no tools are available anymore. Do not call or describe any tool. Using only the "
    "search results and pages already in this conversation, write the final report now in "
    "the exact Markdown structure from your instructions, starting with '# JobFit AI Report'."
)


_US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
# "City, ST": a two-letter state code right after a comma.
_CITY_STATE_RE = re.compile(r",(\s*)([A-Z]{2})\b")


def expand_state_abbreviations(preferences: str) -> str:
    """Spell out "Bend, OR" as "Bend, Oregon" before the preferences reach
    the model. The model copies locations into its search queries, and a bare
    "OR" there is a boolean operator to search engines (see
    tools.normalize_search_query, which can only lowercase it, losing the
    state). Only codes right after a comma are expanded, so ordinary
    uppercase words elsewhere are left alone."""
    return _CITY_STATE_RE.sub(
        lambda m: f",{m.group(1)}{_US_STATES[m.group(2)]}" if m.group(2) in _US_STATES else m.group(0),
        preferences,
    )


def extract_report(text: str) -> str:
    """Strip any narration a local model prepends before the report heading,
    then stamp the report with the date it was generated. Inserted in code
    rather than asked of the model, since the model has no reliable notion of
    the current date and would either omit it or invent one.

    If the model left the heading out but wrote the report itself (starting
    at its first section, "## Best Match"), the heading is added here. The 2B
    report model started doing that once it was started by code rather than
    by its own handoff call (run 181, 2026-12-08)."""
    marker = "# JobFit AI Report"
    first_section = "## Best Match"
    index = text.find(marker)
    if index != -1:
        report = text[index:]
    elif (section_index := text.find(first_section)) != -1:
        log.info("Report heading missing; adding %r before %r", marker, first_section)
        report = f"{marker}\n\n{text[section_index:]}"
    else:
        log.warning(
            "Report marker %r not found in final_output (%d chars); returning unstripped text",
            marker,
            len(text),
        )
        return text
    generated_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    heading_end = len(marker)
    return f"{report[:heading_end]}\n\n*Generated on {generated_date}*{report[heading_end:]}"


def _looks_like_hallucinated_tool_call(text: str) -> bool:
    """Detect a model writing tool-call syntax as plain text instead of using a
    real tool call or writing the report. Observed twice: once as a single
    <tool_call> block, once as five stacked <tool_call> blocks requesting
    read_job_page after it had already been capped and removed from the
    model's toolset."""
    return "# JobFit AI Report" not in text and "<tool_call>" in text


async def run_jobfit_once(cv_text: str, preferences: str) -> tuple[str, JobFitRunContext]:
    """Run the JobFit AI agent once and return the final report markdown plus the
    run context: the URLs it actually observed via search_jobs/read_job_page and
    the text behind them, so the report can be checked against ground truth
    instead of trusting the model's output (report_parser, verify)."""
    preferences = expand_state_abbreviations(preferences)
    prompt = RUN_PROMPT_TEMPLATE.format(cv_text=cv_text, preferences=preferences)
    log.info("Running agent, prompt length=%d chars, max_turns=%d", len(prompt), MAX_AGENT_TURNS)
    log.info("Job preferences used for this search: %s", preferences)
    run_context = JobFitRunContext()
    agents = build_agents()
    run_config = RunConfig(workflow_name="JobFit AI Ollama Search", tracing_disabled=True)
    result = await Runner.run(
        agents.search,
        prompt,
        context=run_context,
        max_turns=MAX_AGENT_TURNS,
        run_config=run_config,
    )

    if result.final_output == READING_DONE:
        # The search agent used up its page reads; code ends its turn there
        # (see agent._stop_once_reading_is_done) and starts the report writer
        # on the same conversation, as a model-made handoff would.
        log.info(
            "Search finished in code after %d page reads; starting the report writer",
            run_context.read_call_count,
        )
        result = await Runner.run(
            agents.report,
            result.to_input_list(),
            context=run_context,
            max_turns=2,
            run_config=run_config,
        )

    if _looks_like_hallucinated_tool_call(result.final_output):
        log.warning(
            "final_output looks like a hallucinated tool call instead of a report "
            "(%d chars); forcing one more turn with an explicit instruction",
            len(result.final_output),
        )
        follow_up_input = result.to_input_list() + [{"role": "user", "content": _FORCE_REPORT_MESSAGE}]
        result = await Runner.run(
            result.last_agent,
            follow_up_input,
            context=run_context,
            max_turns=3,
            run_config=run_config,
        )
        log.info("Forced report retry finished, final_output length=%d chars", len(result.final_output))

    num_items = len(getattr(result, "new_items", []) or [])
    log.info("Agent finished, generated %d run items, final_output length=%d chars", num_items, len(result.final_output))
    log.info(
        "Agent observed %d distinct URLs during the run, called search_jobs %d times",
        len(run_context.seen_urls),
        run_context.search_call_count,
    )
    report = extract_report(result.final_output)
    last_output_tokens = result.raw_responses[-1].usage.output_tokens if result.raw_responses else 0
    if last_output_tokens >= REPORT_MAX_TOKENS:
        log.warning(
            "Report hit the %d-token output limit and was cut off (%d tokens generated)",
            REPORT_MAX_TOKENS,
            last_output_tokens,
        )
        report += (
            f"\n\n*This report was cut off at the {REPORT_MAX_TOKENS}-token length limit; "
            "later sections may be missing.*"
        )
    return report, run_context
