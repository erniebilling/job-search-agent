# How JobFit works

This describes the service as it runs in production on 2026-12-11: what each phase of a run does, which model and prompt it uses, and how the pieces connect. The code is the source of truth. File links point at where each part lives.

The bench work in `bench/` (extraction, per-job scoring, title and detail checks) is not part of production. It is described in [model-test-plan.md](model-test-plan.md).

## The pieces

| Piece | Where it runs | What it does |
| --- | --- | --- |
| `jobfit-web` Deployment | k3s, namespace `jobfit` | Gradio app ([web/app.py](../web/app.py)): upload the CV and edit preferences, read the latest report and past runs. |
| `jobfit-worker` CronJob | k3s, namespace `jobfit` | One run of the agent ([worker/main.py](../worker/main.py)) every 4 hours. |
| SQLite database | PVC `jobfit-data`, at `/data/jobfit.db` | Profile, runs, parsed job entries, and everything each run saw ([jobfit/schema.sql](../jobfit/schema.sql)). |
| llama-server | pi5-llm-1, outside the cluster | Serves the models over an OpenAI-compatible API on port 8080. |
| OpenSERP | k3s, namespace `openserp` | Web search (`/mega/search`) and page fetching (`/extract`). Deployed from the k3s infrastructure repo, not this one. |
| Tekton pipeline | k3s, namespace `jobfit` | Builds the image and redeploys on every push to `main`. |

```
            every 4 h
 CronJob ───────────────► worker pod (python -m worker.main)
                             │
        profile (CV, prefs)  │  run, report, job entries, sources
 web pod ◄──── SQLite on PVC jobfit-data ────►│
 (Gradio)                    │
                             ├──► llama-server on pi5-llm-1:8080
                             │      Qwen3.5-4B (search), Qwen3.5-2B (report)
                             └──► OpenSERP: /mega/search, /extract
```

Both pods use the same image and mount the same ReadWriteOnce volume, so the CronJob has a pod-affinity rule that places the worker on the web pod's node. A profile saved in the web app is used by the next run.

## Configuration

Settings come from the `jobfit-config` ConfigMap ([k8s/configmap.yaml](../k8s/configmap.yaml)). The names still say OLLAMA from an earlier setup. The server is now llama.cpp, which offers the same OpenAI-style API.

| Variable | Value | Used for |
| --- | --- | --- |
| `OLLAMA_BASE_URL` | `http://pi5-llm-1:8080/v1` | Model server. CoreDNS gets a static entry for `pi5-llm-1` from [k8s/coredns-hosts-patch.yaml](../k8s/coredns-hosts-patch.yaml), since the box only advertises itself over mDNS. |
| `OLLAMA_MODEL` | `Qwen3.5-4B-Q4_K_M` | The search agent (phase 1). |
| `OLLAMA_REPORT_MODEL` | `Qwen3.5-2B-Q4_K_M` | The report writer (phase 2). |
| `OPENSERP_BASE_URL` | `http://openserp.openserp.svc.cluster.local:80` | Search and page fetching. |
| `DB_PATH` | `/data/jobfit.db` | The database. |

Limits fixed in code ([jobfit/config.py](../jobfit/config.py)):

| Setting | Value | Meaning |
| --- | --- | --- |
| `MAX_SEARCH_CALLS` | 3 | Searches per run. |
| `MAX_SEARCH_RESULTS` | 10 | Results per search. |
| `MAX_PAGE_READS` | 5 | Pages read per run. |
| `MAX_SCRAPED_CHARS` | 8,000 | Characters of each page shown to the model. The whole page is kept for checking. |
| `MAX_CONSECUTIVE_REPEAT_READ_BLOCKS` | 2 | Repeated reads of an already-read url before reading is switched off. |
| `MAX_AGENT_TURNS` | 25 | Turns for the search agent. |
| `REPORT_MAX_TOKENS` | 3,000 | Output cap for the report. |
| `OLLAMA_TIMEOUT_SECONDS`, `OLLAMA_MAX_RETRIES` | 1,800, 0 | Per-request timeout, with no retries: a retry repeats a 20-minute request. |
| `STALE_RUN_SECONDS` | 5,400 | A run still "running" after this long is marked failed at the next start. |

The CronJob runs at 00:00, 04:00, 08:00, 12:00, 16:00 and 20:00 local time, never overlaps (`concurrencyPolicy: Forbid`), and is killed after 90 minutes (`activeDeadlineSeconds: 5400`).

### Model server

llama-server on pi5-llm-1 runs in router mode: `--models-dir /opt/models --models-max 2 -t 4 -c 32768 -np 1`. It loads a model by the name in the request, keeps at most two loaded (the 4B and the 2B fit together), and serves one request at a time with a 32k context.

Every request uses the same settings ([jobfit/agent.py](../jobfit/agent.py), `_model_settings`):
- `temperature: 0` and `seed: 42`, so runs are as repeatable as CPU inference allows;
- `enable_thinking: false`, because Qwen3.5 otherwise spends its whole budget on hidden reasoning and can return an empty answer;
- tool choice `auto`, with parallel tool calls allowed.

Measured speeds on pi5-llm-1 (2.6 GHz):

| Model | Reading the prompt | Writing |
| --- | --- | --- |
| Qwen3.5-4B | 17-22 tok/s | 2.4-2.9 tok/s |
| Qwen3.5-2B | about 45 tok/s | 4.8-7.5 tok/s at short context, about 3 tok/s at 16k |

## A run, phase by phase

### 0. Setup (worker)

[worker/main.py](../worker/main.py):
1. Creates the tables if needed, and marks any run left "running" for more than 90 minutes as failed.
2. Loads the profile. With no CV text or no preferences, it saves a failed run that says so and stops.
3. Creates a `runs` row and starts capturing the log, which is saved with the run.

The CV text was taken from the uploaded PDF with pypdf when the profile was saved ([jobfit/cv.py](../jobfit/cv.py)), up to 12,000 characters.

### 1. Building the prompt (code)

[jobfit/runner.py](../jobfit/runner.py), `run_jobfit_once`:
- `expand_state_abbreviations` turns "Bend, OR" into "Bend, Oregon", because a bare "OR" in a search query is a search operator.
- The run prompt is `RUN_PROMPT_TEMPLATE` filled with the CV text and preferences (see [The prompts](#the-prompts)).
- A fresh `JobFitRunContext` ([jobfit/context.py](../jobfit/context.py)) records everything the run sees: each search result, the full text of each page read, the links found on those pages, and the call counts that the limits use.

### 2. Search (Qwen3.5-4B, search agent)

The search agent is built with the OpenAI Agents SDK ([jobfit/agent.py](../jobfit/agent.py)). Its system prompt is `SEARCH_AGENT_INSTRUCTIONS`, and it has two tools ([jobfit/tools.py](../jobfit/tools.py)):

- **`search_jobs(query, limit)`** calls OpenSERP `/mega/search`. Before the query goes out, code lowercases OR, AND and NOT so they aren't read as operators, and adds "jobs" if the query has no job word. The tool returns title, url and snippet as JSON, and every url is recorded as seen.
- **`read_job_page(url)`** calls OpenSERP `/extract?format=markdown`. It returns the first 8,000 characters to the model. The whole page is kept, and every link on it is recorded as seen, with the page it came from. Reading a url a second time is refused.

The limits are enforced by hiding tools, not by asking the model to stop. Each tool has an `is_enabled` check, so a tool the model may no longer use disappears from its tool list:
- `search_jobs` disappears after 3 searches, or once reading has stopped.
- `read_job_page` disappears after 5 reads, or after 2 repeated reads in a row.

These rules exist because earlier runs ignored refusals and repeated the same call until the run ran out of turns.

**There are two ways phase 1 ends:**
- **The model hands off.** A handoff to the report writer becomes available once at least one page has been read. The report writer then continues the same conversation.
- **Code ends it.** After every batch of tool calls, `_stop_once_reading_is_done` checks whether reading is used up. If so, it ends the search agent's turn with a marker, and the runner starts the report writer on the same conversation. This is the usual path. It saves a full turn in which the 4B would have read all the page text only to call the handoff.

A typical phase 1 is 2 turns, about 2k and 1.5k prompt tokens, and takes about 3 minutes.

### 3. Report (Qwen3.5-2B, report writer)

The report writer has no tools. Its system prompt is `REPORT_AGENT_INSTRUCTIONS`, and its input is the whole conversation so far: the run prompt with the CV, every search result, and up to 5 pages of 8,000 characters. That's about 15-16k prompt tokens.

It writes one Markdown report with fixed sections: Best Match, Ranked Jobs (a table), Job Notes and Rejected Jobs. Output is capped at 3,000 tokens, and phase 2 takes about 9-10 minutes.

**Two fallbacks in the runner:**
- **A tool call written as text.** If the answer contains `<tool_call>` and no report heading, the runner sends `_FORCE_REPORT_MESSAGE` and lets the same agent try again, for up to 3 turns.
- **A cut-off report.** If the last answer hit the 3,000-token cap, a note saying so is added to the end of the report.

`extract_report` then:
- drops anything before `# JobFit AI Report`;
- adds the heading if the model began at `## Best Match`;
- stamps the report with "Generated on" and the date.

### 4. Checking the report against what was seen (code)

Back in the worker, the report is checked, never trusted:

1. **Parsing** ([jobfit/report_parser.py](../jobfit/report_parser.py)). The rows of the Ranked Jobs and Rejected Jobs tables become job entries. An entry whose url the run never saw, in a search result or on a page it read, is dropped.
2. **Verification** ([jobfit/verify.py](../jobfit/verify.py)). A ranked job is verified only if its company name appears in the text behind its own link: the search result's title and snippet, the page itself, or the page the link was found on. This catches past employers copied from the CV.
3. **Unverified jobs are flagged, not deleted.** They're marked "⚠ unverified" in the Ranked Jobs table, and a note under the title lists them with the reason. They're also left out of `job_entries`.

### 5. Saving (worker)

On success, the run is saved with:
- the annotated report;
- the captured log;
- the job entries;
- every search result and the full text of every page read, in `run_sources`, so a report can be audited later.

On any exception, the run is saved as failed with the error and the log. The web app reads all of this straight from the database.

## The prompts

All prompts are in [jobfit/prompts.py](../jobfit/prompts.py) and [jobfit/runner.py](../jobfit/runner.py). They're copied here as of 2026-12-11; if they differ, the code wins.

### Run prompt (`RUN_PROMPT_TEMPLATE`), the first user message

```text
Find current job postings for this candidate and rank them by fit.
Every search must reflect the candidate's location/remote preference below, not just the role.

Keep the run simple:
- one search (at most 3 if earlier searches returned zero usable jobs; a 4th search will be refused)
- up to five page reads from different sites
- hand off to the report writer

The final report must follow the report writer's instructions exactly.
Use simple wording. Do not use em dashes. Do not use contractions.
Rank at least 5 jobs when search returns at least 5 real job openings; never rank a company that only sells services.
Use search-result backups when fewer than 5 pages are read, copying title/url/company exactly from the search results.
Include rejected jobs with name, link, and reason.

Candidate CV (the candidate's own work history: every company named in it is a past
employer, never a job opening):
{cv_text}

Preferences:
{preferences}
```

### Search agent system prompt (`SEARCH_AGENT_INSTRUCTIONS`)

```text
You are JobFit AI, a focused job-search agent. Your job is only to search and read job
pages, not to write the report. A separate report writer takes over once you hand off.

Tool plan:
- Every search_jobs query MUST include the candidate's location/remote preference from the
  Preferences section (for example add "remote" to the query) so results actually match what
  the candidate wants, not just the job title.
- Every search_jobs query must ask for jobs (for example "senior brand designer jobs remote").
  Write locations in full (for example "Bend Oregon") and never use OR, AND or quotes as search
  operators.
- Call search_jobs once with limit 10. Only call it again if that search returned zero usable
  jobs, and never call it more than 3 times total; a 4th call will be refused.
- Do not keep searching to find a better query. As soon as search_jobs returns any usable
  results, move on to read_job_page.
- You MUST call read_job_page at least once before handing off. Never hand off after
  search_jobs alone with nothing read.
- Read at most 5 direct job pages with read_job_page.
- Prefer job pages from different domains/companies over reading two pages from the same site.
- Prefer a url for one specific job posting over a search results page, a jobs directory, or
  any other page that lists many postings. A listing page's own content only has real value if
  it links out to individual postings with real details; a listing page with no useful detail
  wastes a read. If a search result looks like a directory or listing page, pick a different,
  more specific result when one is available.
- Never read a page that is not about a job opening: a company homepage, an agency or studio
  selling its services, a portfolio, a freelancer marketplace offering services, or an article.
  A result only counts if it is a job posting or a list of job postings.
- Avoid broad search pages, expired jobs, and LinkedIn unless no better source exists.
- search_jobs and read_job_page stop being offered once their limits are reached. If you cannot
  find search_jobs or read_job_page in your available tools, that means the limit was reached.
  Do not write a tool call as text and do not ask for a tool that is not available.
- Once you have read at least one real page, you may hand off to the report writer as soon as
  you judge you have enough good results, instead of using your full search/read budget. Do
  this by calling the handoff tool. Do not write the report yourself; only the report writer
  produces the final Markdown.
```

The tools' descriptions, which the model also sees, are their docstrings:
- `search_jobs`: "Search the web for job listings and return compact JSON results."
- `read_job_page`: "Scrape one job listing URL and return markdown text."

### Report writer system prompt (`REPORT_AGENT_INSTRUCTIONS`)

```text
You are the JobFit AI report writer. A search agent already ran search_jobs and read_job_page
for you; do not call any tool or ask for one. Using only the search results and page content
already in this conversation, write the final report now.

Report rules:
- Keep the report simple, clear, and practical.
- Use short bullets.
- Do not use em dashes.
- Do not use contractions.
- Do not add text before or after the report.
- Only a real job opening can go in Best Match, Ranked Jobs or Job Notes: a specific role a
  company is hiring for. A company that sells services (for example a design agency, studio,
  consultancy, or freelancer offering work), a company homepage, a portfolio, or an article is
  not a job, even if it matches the candidate's field. Put those in Rejected Jobs with the
  reason "Not a job opening".
- Copy each job's company and title from the search result or page that its link points to.
  The companies in the candidate's CV are past employers, not openings: never list one as a
  job unless that same page or search result shows it is hiring. If a page does not name the
  company, write "Not listed" rather than guessing.
- Every fact in Why it fits and Concerns must come from the job's page or search result.
  The CV is only for judging fit, never a source of facts about the job.
- Include every job opening you read with read_job_page in Ranked Jobs and Job Notes, not only the best match.
- Include at least 5 jobs in Ranked Jobs and Job Notes if search results contain at least 5 usable job openings.
  Fewer is fine; never pad the list with results that are not job openings.
- If fewer than 5 pages were scraped, fill the remaining entries directly from search_jobs results
  that are clearly job openings.
- For a backfilled entry, copy the title, url, and company straight from that search result. Never invent a company name, url, or detail that is not in the search result or a scraped page.
- Prefer search results from different domains over repeating the same domain, and never reuse the same url for more than one entry.
- Add rejected jobs at the end with name, link, and rejection reason.
- Every job must include a clickable Markdown link.
- Every job must have one apply decision: Apply, Maybe, or Do not apply.

Use exactly this Markdown structure:
```

The prompt continues with the report template, abbreviated here:
- `# JobFit AI Report`;
- `## Best Match`: role, company, apply decision, fit score out of 100, link, and three reasons;
- `## Ranked Jobs`: a table with columns Rank, Role, Company, Apply?, Fit and Link;
- `## Job Notes`: one entry per job, with decision, score, link, and bullets for "Why it fits", "Concerns" and "Application angle";
- `## Rejected Jobs`: a table with columns Job, Link and Reason.

The parser depends on the exact column order of both tables.

### Retry message (`_FORCE_REPORT_MESSAGE`)

Sent only when the report writer's answer looks like a tool call written as text:

```text
You did not write the report. Instead you wrote text that looks like a tool call, but no tools
are available anymore. Do not call or describe any tool. Using only the search results and
pages already in this conversation, write the final report now in the exact Markdown structure
from your instructions, starting with '# JobFit AI Report'.
```

## Database

[jobfit/schema.sql](../jobfit/schema.sql), with access functions in [jobfit/db.py](../jobfit/db.py):

| Table | Holds |
| --- | --- |
| `profile` | One row: CV file name, the PDF, its extracted text, the preferences, when they were updated. |
| `runs` | One row per run: start and finish times, status (`running`, `success`, `failed`), error, report Markdown, model name, captured log. |
| `job_entries` | Parsed rows from each report's tables: rank, title, company, url, fit score, apply decision, rejection reason, whether it was rejected. Only verified entries. |
| `run_sources` | Every search result (`kind = 'search_result'`, with its query) and every page read (`kind = 'page'`, full text) for each run. |

## Web app

[web/app.py](../web/app.py) has three tabs:
- **Profile:** upload a CV PDF and edit the preferences. Leaving the file empty keeps the stored CV and changes only the preferences.
- **Latest Report:** the newest successful run's report.
- **History:** pick any past run to see its report.

The web app doesn't start runs. It only reads and writes the database. It's served through a ClusterIP Service and an Ingress at `jobfit.broken-top.com` ([k8s/ingress-web.yaml](../k8s/ingress-web.yaml)).

## Build and deploy

1. A push to `main` on GitHub sends a webhook through the Cloudflare tunnel to the shared Tekton EventListener ([tekton/trigger.yaml](../tekton/trigger.yaml)).
2. The trigger starts the `jobfit-build-deploy` pipeline. It clones the repo, builds the image with Kaniko ([Dockerfile](../Dockerfile), Python 3.13 with pinned packages), and pushes it to the in-cluster registry.
3. The deploy task updates the web Deployment and the worker CronJob to the new image.

A manual run can be started with:

```bash
kubectl create job --from=cronjob/jobfit-worker jobfit-worker-manual-1 -n jobfit
```

## Known weak points

From the test plan's findings, as of 2026-12-11:
- The 2B report writer often gives several jobs the same search-results link, makes up details, writes only one Job Notes entry, and makes poor apply decisions. Code checking catches made-up companies and links, but not made-up details.
- Phase 2 reads about 16k tokens of raw page text, which is most of a run's 12 minutes.
- Listing pages, such as Indeed and LinkedIn search results, fill the 5 page reads with many jobs, but only the first 8,000 characters of each reach the model.
