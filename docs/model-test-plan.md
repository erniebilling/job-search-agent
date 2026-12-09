# Model and parallelism test plan

Goal: pick the model for each phase of a JobFit run, and find out whether a
parallel per-page step on the Pi 5 cluster nodes makes runs faster and reports
better. Written 2026-12-07.

## What a run does today

| Phase | Model (configmap) | Work | Typical size |
| --- | --- | --- | --- |
| 1. Search | `OLLAMA_MODEL` = Qwen3.5-4B | Plan the query, call `search_jobs`, pick up to 5 pages for `read_job_page` | 2 turns, ~2k + ~1.5k prompt tokens, 50-550 output tokens |
| 2. Report | `OLLAMA_REPORT_MODEL` = Qwen3.5-2B | Read the whole conversation (CV, search results, 5 pages) and write the Markdown report | ~15-16k prompt tokens, 1-3k output tokens (capped at 3,000) |

Since commit f5e209f, code starts phase 2 as soon as the page reads are used up.
Phase 1 never reads page text, unless the model hands off early by itself.

### Baseline measured on 2026-12-07 (pi5-llm-1, 2.6 GHz, llama.cpp router mode)

| Model | Prompt reading | Output | Notes |
| --- | --- | --- | --- |
| Qwen3.5-4B | 17-22 tok/s | 2.4-2.9 tok/s | |
| Qwen3.5-2B | ~45 tok/s (pi5-llm-1); ~35 tok/s (pod on pi5-2, stock clock) | 4.8-7.5 tok/s short context; ~3 tok/s at 16k context | |
| Whole run 181 | | | 12 min: phase 1 about 3 min, phase 2 about 9.5 min |

### Known report quality problems with the 2B (runs 179-181 and two replays)

- Several ranked jobs share one search-results link instead of each job's own posting.
- Some links are made up, for example `indeed.com/q-sodexo-l-remote-jobs.html`; the parser drops these.
- Details are made up, for example "Databricks is a major tech company in Bend, OR".
- Table rows have the wrong number of cells, and Rejected Jobs rows often have no links.
- Usually only 1 Job Notes entry instead of 5.
- One run (2026-12-07 manual) wrote 6,200+ tokens without stopping. This could not be reproduced; the 3,000-token cap now bounds it.

## Candidates

All files are Q4_K_M, text only (no mmproj files needed).

| Model | GGUF file (repo) | File size | Fits an 8 GB cluster node? |
| --- | --- | --- | --- |
| Qwen3.5-2B (current report model) | `Qwen3.5-2B-Q4_K_M.gguf` (unsloth/Qwen3.5-2B-GGUF) | 1.28 GB | Yes, easily |
| Qwen3.5-4B (current search model) | `Qwen3.5-4B-Q4_K_M.gguf` (unsloth/Qwen3.5-4B-GGUF) | 2.74 GB | Yes |
| Qwen3.5-9B | `Qwen3.5-9B-Q4_K_M.gguf` (unsloth/Qwen3.5-9B-GGUF) | 5.68 GB | No (pi5-llm-1 only) |
| Gemma 4 E4B | `gemma-4-E4B-it-Q4_K_M.gguf` (unsloth/gemma-4-E4B-it-GGUF) | 4.98 GB | Too tight next to openserp and Longhorn |
| Granite 4.2 8B | `granite-4.2-8b-Q4_K_M.gguf` (ibm-granite/granite-4.2-8b-GGUF) | 5.35 GB | No |
| Ministral 3 8B | `Ministral-3-8B-Instruct-2512-Q4_K_M.gguf` (mistralai/Ministral-3-8B-Instruct-2512-GGUF) | 5.20 GB | No |

Output speed on this hardware is limited by memory bandwidth, so it scales
roughly with file size. Expect the 8-9B models to write at about 1-1.5 tok/s
and read prompts at about 8-10 tok/s. Gemma 4 E4B activates about 4.5B
parameters per token, so it may land nearer the 4B.

**This rules some combinations out.** A 9B model reading today's ~16k-token
report prompt would take about 30 minutes before writing a word, which is past the
30-minute request timeout. So the larger models can only be tested as report
writers on the compact input produced by the per-page step (Track C).

## Prerequisites (do first)

1. **llama.cpp support.** pi5-llm-1 runs build `7258196`. Load each candidate once.
   - If Gemma 4, Granite 4.2 (hybrid Mamba) or Ministral 3 fails to load, upgrade llama.cpp on pi5-llm-1.
   - Record the exact build used. The 2B cluster pods (`ghcr.io/ggml-org/llama.cpp:server`) must run the same commit, so speed and quality comparisons are fair.
2. **Smoke test per model.** Use the replay harness's probe:
   - Does it make a real tool call (not tool-call text)?
   - Does turning thinking off actually work? `enable_thinking` is a Qwen template option; Gemma 4 and Granite 4.2 have their own switches, and Ministral 3 Instruct has none. Measure the reasoning tokens with thinking off; it must be 0.
   - Does it stop on its own?
3. **Frozen inputs (fixtures).** Sites now block repeated page fetches, and live search results change from hour to hour. A fair comparison needs identical inputs. Record 3 fixture cases once, each holding the profile, the search results JSON and the 5 page texts:
   - F1: the current profile (senior graphic/brand designer, Bend OR or remote US), from a fresh search.
   - F2: the app's `DEFAULT_PREFERENCES` (remote AI/technical writer). This checks that a model is not only good at design searches, on a different mix of pages (LinkedIn job cards as well as Indeed). Its CV is a made-up technical writer CV (`cv.md` in the fixture) with a deliberate mix of strong and weak fits, since the user's own CV is for design roles.
   - F3: a profile whose pages are mostly single job postings rather than listing pages, to check that the pipeline does not only work on listing pages.

   For each fixture, label by hand which search results are job postings, job listing pages, or neither (agencies, articles). Also label the individual postings (title, company, URL) visible on each page. These labels are the answer key.
4. **Protect production.** pi5-llm-1 serves the real runs (every 4 hours, at 00:00, 04:00, ... 20:00 cluster time, about 15 minutes each).
   - Either suspend the `jobfit-worker` CronJob during a test session, or run tests only between runs.
   - During tests set `--models-max 1`, so two large models are never loaded together. An 8B model with a 32k context needs up to about 10 GB.
   - Restore the production `LLAMA_ARGS` afterwards.

## Harness

In `bench/`. The scripts import the app's own code, so they run in a pod that
uses the app's image (`bench/pod.sh`), not on the Mac.

- `bench/record_fixture.py`, `bench/draft_labels.py`: record a fixture through openserp and draft its answer key (done: F1-F3).
- `bench/fixture.py`: shared code. It answers the app's openserp requests from the fixture, so the real `search_jobs` and `read_job_page` run unchanged. It also logs each model turn: seconds, tokens, tool calls, and llama-server's prompt and generation time from `/metrics`.
- `bench/run_phase1.py MODEL FIXTURE`: the app's `run_jobfit_once` with the real search model and a stub report writer. Logs the queries as the model wrote them (before `normalize_search_query`), the pages it read, the turns and how its turn ended.
- `bench/run_phase2.py MODEL FIXTURE [--reads auto|0,1,5|phase1:FILE]`: a scripted search makes the fixture's search and reads a fixed set of pages, then `run_jobfit_once` runs the real report model exactly as production does. Saves the report and its timings.
- `bench/run_map.py MODEL FIXTURE --servers URL[,URL...]`: Track C1/C2. One request per page, spread over the servers (one at a time each). The JSON is constrained to a schema by llama-server (`--no-schema` to test without). Code then keeps job openings whose url is on their page, rewrites Indeed job-key links to the posting (`viewjob?jk=`), and drops duplicates: that list is the compact input.
- `bench/run_phase2.py MODEL FIXTURE --compact MAPFILE`: Track C3. As phase 2, but each page read returns the map step's job list for that page (Markdown links, so the app's link and grounding checks still apply).
- `bench/llm-pods.yaml`: Track C2's extra servers, one Qwen3.5-2B pod per Pi 5 node (`kubectl -n jobfit scale deploy/bench-llm --replicas=N`; `bench/pod.sh servers` lists their urls).
- `bench/score.py`: the automatic checks below, one CSV per track in `bench/results/`: `phase1.csv`, `phase2.csv`, `map.csv`, `phase2c.csv`.
- `bench/serve_model.sh start MODEL.gguf | stop | status`: run on pi5-llm-1. Stops production llama-server and serves one test model on port 8091 with production's settings and a 32k context; `stop` restarts production.

Typical session (Mac, repo root):

```sh
bench/pod.sh up && bench/pod.sh sync ~/path/to/profile.json   # CV for F1 and F3
ssh pi5-llm-1.local /opt/models-test/serve_model.sh start gemma-4-E4B-it-Q4_K_M.gguf
bench/pod.sh run run_phase1.py gemma-4-E4B-it-Q4_K_M F1 --cv profile.json
bench/pod.sh run score.py --cv profile.json && bench/pod.sh fetch
ssh pi5-llm-1.local /opt/models-test/serve_model.sh stop
```

Results (`bench/results/`) hold reports built from the CV, so they are
git-ignored like the fixtures.

Every run uses temperature 0 and seed 42, as production does. With a fixed
build and identical input, repeats give the same output, so the variety comes
from the 3 fixtures rather than from repeats.

## Track A: phase 1 (search agent)

Models: Qwen3.5-4B (baseline), Qwen3.5-9B, Gemma 4 E4B, Granite 4.2 8B,
Ministral 3 8B. Also Qwen3.5-2B, as the floor.

Automatic checks per run:

- Tool calls are valid: real calls with valid arguments, no `<tool_call>` text, no repeat reads.
- The query includes the role, the location in full and a job word, and uses no operators. Measure this before `normalize_search_query` rewrites it.
- URL picks: the share of the 5 chosen URLs that the answer key marks as a posting or listing. Count picks of agencies and articles separately.
- Different domains among the picks.
- Wall time and turns: prompt and output tokens, and seconds per turn.

Runs: 6 models x 3 fixtures = 18 runs. At about 3-15 minutes each, about 3 hours.

## Track B: phase 2 (report writer) on today's raw input

Models: Qwen3.5-2B (baseline) and Qwen3.5-4B only. The larger models cannot
read a ~16k-token prompt within the timeout; see above.

Automatic checks per report:

- **Format:** has the heading (before the code fix adds it), all four sections, and the right number of cells in every table row.
- **Links:** every link was seen during the run (the parser's check); each ranked job has a distinct link; the share of links that are an individual posting rather than a listing page.
- **Grounding:** each ranked company and title appears in the fixture's page or search text.
- **No non-jobs:** none of the answer key's "neither" results is ranked.
- **Completeness:** the number of ranked jobs, and the number of Job Notes entries (5 expected).
- **Length and time:** output tokens, and whether the 3,000-token cap was hit; prompt and output time.

A person also gives each report a 1-5 usefulness score: would you act on it?
About 6 reports to read.

Runs: 2 models x 3 fixtures = 6 runs, about 15-25 minutes each.

## Track C: per-page step in parallel ("map"), then the report on compact input

The new step: each fetched page goes to its own model request with a short prompt.

- **Prompt:** "List the job openings on this page as JSON: title, company, location, remote, url, is_job_opening. Use only URLs that appear on the page." Each request is about 2.5k prompt tokens.
- **Then:** code scores and dedupes the entries, and the report writer gets a ~1.5-2k-token JSON summary instead of ~16k tokens of raw pages.
- **This is what makes the larger models usable as report writers.**

C1. Extraction quality (model x fixture, all 5 pages of each):
- Models: Qwen3.5-2B, Qwen3.5-4B, Gemma 4 E4B, Granite 4.2 8B. The last two run on pi5-llm-1 only.
- The JSON is valid, every time.
- Posting recall and precision against the answer key.
- Every `url` appears among the page's links (the run already extracts those).
- The share of entries pointing at their own posting rather than the listing page.
- Seconds per page.

C2. Parallel speed (Qwen3.5-2B and, if it fits comfortably, Qwen3.5-4B):

| Setup | Instances |
| --- | --- |
| Serial on pi5-llm-1 | 1 |
| pi5-llm-1 plus 1 cluster pod | 2 |
| pi5-llm-1 plus 3 cluster pods | 4 |
| pi5-llm-1 plus 4 cluster pods | 5 (one page each) |

- Each cluster pod runs the same llama.cpp commit with `-c 8192 -np 1`. It requests 2 CPUs and 3 GiB, with a limit of 4 CPUs.
- **Measure:** the wall time for all 5 pages, and each node's CPU while the pods run. Check that openserp and Longhorn stay healthy.
- **Watch pi5-4:** it already has about 1.9 of its 4 CPUs requested. A 2-CPU request may not fit there.

C3. Report on compact input:
- Models: Qwen3.5-2B, Qwen3.5-4B, Qwen3.5-9B, Gemma 4 E4B, Granite 4.2 8B, Ministral 3 8B.
- Input: the best C1 extraction output for each fixture.
- The same automatic checks and 1-5 human score as Track B, which allows a direct comparison of raw versus compact input.
- Runs: 6 models x 3 fixtures = 18 runs.

## Deciding

1. **Report quality first.** Choose the Track B or C3 setup with the best human scores whose automatic checks pass:
   - no made-up links;
   - no agencies;
   - at least 4 of 5 Job Notes;
   - correct tables.
2. **Then time.** The whole run must stay well inside the CronJob's 90-minute limit, ideally under 30 minutes. Each single request must stay under the 30-minute timeout.
3. **Phase 1:** pick the fastest model whose URL picks are at least as good as the 4B's, with no invalid tool calls.
4. **Parallel step:** adopt it if C1 extraction from the chosen small model is reliable (valid JSON and correct URLs at least 90% of the time), and either:
   - C3 reports are clearly better than Track B, or
   - the run is at least 30% faster.

   Run cluster pods only if C2 shows a real gain over serial on pi5-llm-1 without disturbing openserp.

Output: `bench/results.csv`, plus a short summary table in this file with the
chosen setup, and the `k8s/configmap.yaml` and llama-server changes needed to
deploy it.

## Rough schedule

| Step | Machine time |
| --- | --- |
| Prerequisites, smoke tests, fixtures and answer key | half a day, about 1-2 hours of it hands-on labelling |
| Track A | about 3 hours |
| Track B | about 2 hours |
| Track C1 + C2 | about 3 hours |
| Track C3 | about 4-5 hours (the large models write slowly) |

Most of this can run unattended overnight with the CronJob suspended. The
human scoring is about 25 reports at a few minutes each.
