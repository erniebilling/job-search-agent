import os

OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:8b")
# Used to write the final report after search_agent hands off. Report writing
# is one large generation over the full accumulated context (all search
# results plus every scraped page), the single most expensive turn in the
# whole run, where raw throughput matters more than the extra judgment a
# bigger model brings to picking search queries and urls one at a time.
# Defaults to OLLAMA_MODEL so a single model is used end to end unless this is
# set explicitly.
OLLAMA_REPORT_MODEL = os.environ.get("OLLAMA_REPORT_MODEL", OLLAMA_MODEL)
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://host.docker.internal:11434/v1")
OPENSERP_BASE_URL = os.environ.get("OPENSERP_BASE_URL", "https://openserp.broken-top.com")
DB_PATH = os.environ.get("DB_PATH", "jobfit.db")

MAX_AGENT_TURNS = 25
MAX_SEARCH_RESULTS = 10
MAX_SEARCH_CALLS = 3
MAX_PAGE_READS = 5
MAX_SCRAPED_CHARS = 8000

# Upper bound on the report writer's output. A normal report is about
# 1,500-2,000 tokens. Without a cap, one run (2026-12-07) generated 5,900+
# tokens at ~3 tok/s and was still going when the CronJob's
# activeDeadlineSeconds killed it, so the run produced nothing. At this cap a
# runaway report ends after ~15-20 minutes instead, and since Best Match and
# Ranked Jobs come first, a cut-off report still yields usable entries.
REPORT_MAX_TOKENS = 3000

# A model can keep retrying read_job_page on a url it has already read,
# getting the "already read" block every time without ever hitting
# MAX_PAGE_READS (that only counts successful new reads). One real run did
# this 15 times in a row until MaxTurnsExceeded killed it. After this many
# consecutive repeat-url blocks, read_job_page is disabled the same way it is
# once MAX_PAGE_READS is reached, since keeping it available is not leading
# anywhere new.
MAX_CONSECUTIVE_REPEAT_READ_BLOCKS = 2

# Per-request timeout for the model server, with no automatic retries
# (OLLAMA_MAX_RETRIES). The openai client's defaults (600s, 2 retries) do not
# fit this hardware: a long reply legitimately takes 20+ minutes, and a retry
# repeats the whole request from scratch. On 2026-12-07 a report reply hit the
# old 2400s timeout, the client retried it, and the retry used up the rest of
# the CronJob's 90-minute deadline, so the run saved nothing.
#
# The longest request now is the report: ~6 min to read a ~16k-token prompt on
# the 2B model plus up to REPORT_MAX_TOKENS (3,000) at ~3 tok/s, ~23 min in
# all. 30 min leaves margin; a request that takes longer is stuck, and failing
# the run is better than waiting it out. llama-server drops a request when the
# client disconnects (seen in its logs on 2026-12-07), so a timeout frees the
# slot rather than leaving the request running.
OLLAMA_TIMEOUT_SECONDS = 1800
OLLAMA_MAX_RETRIES = 0

# A worker run still marked 'running' after this long cannot still be alive:
# the CronJob's activeDeadlineSeconds (k8s/cronjob-worker.yaml) kills the pod
# at 5400s. The worker marks such runs failed on startup. Keep this at least
# as large as activeDeadlineSeconds so an in-progress run is never touched.
STALE_RUN_SECONDS = 5400
