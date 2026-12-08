from dataclasses import dataclass, field


@dataclass
class JobFitRunContext:
    """Tracks URLs the agent actually observed, so the report can be checked
    against ground truth instead of trusting the model's transcription. Also
    tracks how many times search_jobs and read_job_page have been called, so
    a model that keeps re-searching or re-reading the same thin page instead
    of making progress (observed running 19 searches in a row for over an
    hour without ever calling read_job_page, and separately re-reading the
    same two thin FlexJobs URLs 24+ times) can be cut off in code rather than
    relying on it following an advisory prompt rule."""

    seen_urls: set[str] = field(default_factory=set)
    search_call_count: int = 0
    read_call_count: int = 0
    read_urls: set[str] = field(default_factory=set)
    repeat_read_block_count: int = 0

    # The text behind each url, so report entries can be checked against
    # what the pages actually said (jobfit.verify) and saved with the run
    # for auditing (db.save_run_sources). A url seen only as a link on a
    # page that was read maps to that page via link_sources.
    search_results: list[dict] = field(default_factory=list)  # {query, title, url, description}
    page_texts: dict[str, str] = field(default_factory=dict)  # url read -> full fetched markdown
    link_sources: dict[str, str] = field(default_factory=dict)  # linked url -> url of the page it was on
