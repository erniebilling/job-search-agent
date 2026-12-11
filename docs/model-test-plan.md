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
   - F4 (added 2026-12-10): "remote data analyst jobs", with a made-up data analyst CV (healthcare claims and SaaS BI, Columbus OH) and preferences for remote data or BI analyst roles. Recorded to test the title rule on a job search it was not written for. Its labels give a reason (`note`) for every posting marked not relevant.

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
- `bench/score.py`: the automatic checks below, one CSV per track in `bench/results/`: `phase1.csv`, `phase2.csv`, `map.csv`, `phase2c.csv`, `scoring.csv`. Report runs also get `rank_auc` (the share of relevant / not-relevant pairs where the relevant job ranks higher: 1.0 perfect, 0.5 chance) and `decisions_ok` (relevant jobs get Apply or Maybe, others Do not apply).
- `bench/code_table.py`: with `run_phase2.py --code-table`, the model writes only Job Notes and Rejected Jobs; code builds Best Match and Ranked Jobs from the notes, sorted by fit score.
- `bench/gold_compact.py FIXTURE [--seed N]`: a compact input built from the answer key instead of a model: 12 labelled postings (up to half not relevant) from up to 5 pages, each with its real title, company, link, a page excerpt and a work arrangement read by code. Seed 1 writes `gold.json`, other seeds `gold-sN.json`. This tests the report writer's judgement without extraction errors.
- `bench/run_scoring.py MODEL FIXTURE --compact MAPFILE`: per-job scoring. One grammar-constrained request per job (why, concern, fit, decision, angle); code builds the whole report. `--compare` adds one request that ranks all jobs side by side; `--code-decisions` takes the decision from the job title (below); `--rebuild RUNFILE --label L` reapplies code decisions to a saved run without a model.
- `bench/title_match.py`: Apply / Do not apply / unknown from a job title and the preferences. `bench/detail_checks.py`: stated reasons to skip a job, read from its details (remote only in another state, part time, freelance, junior or level I for a senior candidate, a required clearance). `bench/record_postings.py FIXTURE [--delay S]` fetches the page behind every LinkedIn posting in a fixture's labels through openserp, as production would, into `fixtures/<F>/postings/`; `bench/posting_page.py` reads one (found or closed, description, employment type). `bench/rescore_decisions.py [--runs SUBSTRING] [--detail] [--pages]` compares the model's decisions, the title rule and both with the detail checks on saved runs, with a total per fixture.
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

## Findings: Track C and report judgement (2026-12-08 to 2026-12-10)

### C1: extraction

- **JSON output was replaced by a line format** (`NONE`, `ONE | title | company | location`, or `LIST` and one `L<tag> | title | company | location` line per job), constrained by a grammar. It is shorter to write and always parses.
- **Listing pages fail with both small models.** On F1's Indeed, LinkedIn and job-board pages the 2B and 4B both:
  - repeat lines until the token cap (about 5 minutes a page);
  - treat skill tags and page chrome as jobs;
  - shift columns, and give one link to many rows.
  
  Both are far below the 90% bar in Deciding. `bench/draft_labels.py` already reads Indeed and LinkedIn listings with code and no mistakes.
- **Single postings and dead pages work if code picks the grammar.** Asking the model to choose the page kind did not help: it chose `LIST` for every posting. What worked:
  - a page with at most 5 link tags, whose title does not read like a list ("jobs", "careers", "openings"), gets a grammar that allows only `NONE` or one `ONE` line;
  - every other page gets the `LIST` grammar, capped at 30 lines.
  
  On F3 the 2B then found 4 of the 4 labelled postings, with precision 0.67, in about 81 s for 5 pages (5-30 s a page). It answered `NONE` correctly on every dead or empty page.
- **The models misreport remote work**, for example "Karlsruhe, Germany (remote)" for an onsite job. Code now reads the work arrangement from a posting's page text (onsite wording wins over remote) and removes the model's own "remote" claims from the location.
- The 4B was slower than the 2B and no more accurate.

### C2: parallel pods

Not run. Parallelism only spreads the cost of an extraction step that does not work on listing pages; `bench/llm-pods.yaml` was not deployed.

### C3: report on compact input (F3)

| Setup (Qwen3.5-2B unless noted) | Time | Result |
| --- | --- | --- |
| Full pages (Track B) | 595 s | Missed ShopMy, the only relevant job; ranked 2 non-jobs |
| Compact input | 81 s extraction + 444 s report | ShopMy is Best Match; all links point at postings; contradictory scores; ranked an expired job |
| Compact input, NONE pages dropped, code-built tables | 81 s + about 300-340 s | Well-formed report; still misjudged fit (rated an onsite job in Germany as remote) |
| Same, Qwen3.5-4B writing | about twice as long | Tidier notes, but made up a job from a search result and scored Twine's board page highest |

Compact input and code-built tables fix the report's structure. What is left is the model's judgement of fit.

### Report judgement on gold input (F1, F2)

**Whole report, one sample of 12 jobs per fixture:**

| Model | F1 rank_auc | F2 rank_auc | Decisions right | Jobs covered | Time per report |
| --- | --- | --- | --- | --- | --- |
| Qwen3.5-2B | 0.83 | 0.67 | 9/14 | 4 and 10 of 12, cut off at 3,000 tokens | 10-11 min |
| Qwen3.5-4B | – | 0.33 | 8/10 | 5 of 12 | 16 min |
| Gemma 4 E4B | 1.0 | 1.0 | 8/15, never says Do not apply | 8 and 7 of 12 | 14-20 min |
| Qwen3.5-9B | 1.0 | 0.64 | 11/15, strict | 5 and 10 of 12 | 25-27 min |

No model listed all 12 jobs. That led to per-job scoring, where every job gets a note by design.

**Per-job scoring (Gemma 4 E4B):**
- One request per job: about 30 s and 95 output tokens each, about 8 minutes for 12 jobs.
- llama-server's prompt cache works for Gemma: after the first job it reads only 40-80 new tokens. For the 2B it re-reads about 500.
- Judged one at a time, Gemma's scores bunch together, and it almost never says Do not apply.

**Noise: three gold samples (seeds 1-3) per fixture, Gemma 4 E4B:**

| Setup | F1 rank_auc (average) | F2 rank_auc (average) | Decisions right F1 / F2 |
| --- | --- | --- | --- |
| Whole report | 1.0 / 1.0 / 0.53 (0.84) | 1.0 / 0.78 / 0.83 (0.87) | 14/23, 15/29 |
| Per-job scores | 0.80 / 0.95 / 0.89 (0.88) | 0.56 / 0.83 / 0.62 (0.67) | – |
| Per-job + comparison step | 0.88 / 1.0 / 0.97 (0.95) | 0.58 / 0.69 / 0.25 (0.51) | 26/36, 17/36 |
| **Per-job + three tiers from the title** | 0.84 / 1.0 / 0.94 (0.93) | 0.50 / 1.0 / 0.67 (0.72) | 30/36, 18/36 |

- **One setup can score anywhere from 0.53 to 1.0 depending only on which 12 jobs are sampled.** Small prompt changes moved scores by 0.06-0.16. A real difference between setups would need about 10 samples each.
- **F1's three samples share 8-9 of their 12 jobs,** because F1 has only 4 not-relevant postings, so they count as about one test. F2's samples share 2-3.
- **The comparison step did worse on F2 than the per-job scores in all three samples,** once below chance.
- **No model makes reliable apply decisions.** Gemma's are right about 50-70% of the time however it is asked.

**Apply decisions from the job title** (`bench/title_match.py`):
- The role noun the preferences name, with every word in front of it found in the preferences → Apply.
- The same role noun with another discipline ("Senior Product Designer" for a brand designer) → Do not apply.
- A role the rule does not recognise → Maybe.
- Jobs are ordered by tier, then by Gemma's per-job fit score.

Results of the title rule:
- **Apply was right every time** in all six runs.
- **Do not apply is wrong for relevant titles that use other words:** "Visual Designer", "Print & Textile Designer", "Technical Communications Writer", "Technical Content Developer".
- **On F2, 7-9 of 12 jobs land in Maybe.** Writing roles named "Author", "Editor" or "Developer Advocate" don't match "writer".
- The rule was written after seeing these titles. F4 tests it on a different job search (below).

### F4: the title rule on a different job search

F4's pages are 2 Indeed pages and 1 LinkedIn page (71 postings, 68 distinct); the other job boards have no postings in their text. Of the 68, 19 are labelled not relevant:

- likely clearance at a defense or government contractor (8; inferred from the employer, not stated);
- remote only in another state (4);
- junior, level I or part time (4);
- another specialty: Workday systems, ML accuracy, academic research, business requirements (4).

**The title rule on all 68 postings:**

| | Relevant | Not relevant |
| --- | --- | --- |
| Rule says Apply | 40 | 18 |
| Rule says Do not apply | 9 | 1 |

- Apply is no longer always right. The not-relevant jobs are mostly titled "Data Analyst", like the relevant ones.
- Do not apply is mostly wrong. Healthcare titles ("Pharmacy Data Analyst", "Utilization Management Data Analyst") use words the preferences do not contain, so the rule reads them as another discipline.

The rule works only when titles separate good jobs from bad ones, as brand and product designers do in F1.

**Gemma 4 E4B per-job scoring on three F4 gold samples** (12 jobs, 6 relevant, about 6.5 minutes each):

| | Seed 1 | Seed 2 | Seed 3 | Average or total |
| --- | --- | --- | --- | --- |
| rank_auc, Gemma's fit score | 0.83 | 0.72 | 0.64 | 0.73 |
| rank_auc, tier then fit | 0.83 | 0.58 | 0.64 | 0.68 |
| Gemma's decisions right | 6/12 | 6/12 | 6/12 | 18/36 |
| Title-rule decisions right | 6/12 | 5/12 | 5/12 | 16/36 |

Gemma said Do not apply to none of the 36 jobs. Both it and the title rule score at the base rate: the reasons these jobs are wrong are mostly not in the input. LinkedIn cards give only title, company and city. Where Indeed's snippet does state a reason ("Remote in California", part time at $20-30k), Gemma did not act on it.

### Detail checks

`bench/detail_checks.py` reads only what a posting states outright, so it can say no but never yes. Apply decisions right, three Gemma per-job samples per fixture:

| | F1 | F2 | F4 |
| --- | --- | --- | --- |
| Gemma's own decision | 24/36 | 18/36 | 18/36 |
| Title rule, two tiers | 30/36 | 26/36 | 16/36 |
| Title rule, three tiers | 30/36 | 18/36 | 16/36 |
| Gemma + detail checks | 24/36 | 21/36 | 24/36 |
| Three tiers + detail checks | 30/36 | 21/36 | 22/36 |

- **No false alarms.** Across every job in the gold samples (44 relevant), no check fired on a relevant job. F1's "Remote in Oregon" jobs pass, because the candidate is in Oregon.
- **They catch few bad jobs:**
  - 0 of F1's 4;
  - 2 of F2's 13 (freelance AI trainer jobs);
  - 4 of F4's 13 (another state twice, part time, level I).
- **Most remaining mistakes need more input or judgement.** Clearance jobs that are only LinkedIn cards have no wording to read, and a job in a different specialty can't be matched by a pattern.

### LinkedIn posting pages (F4)

LinkedIn search cards give only title, company and city. To see whether the job's own page says more, all 60 of F4's LinkedIn postings were fetched through openserp's `/extract`.

- **Fetching works.** About 2 s per page. 7 returned 502 at first and worked on a retry with a 6 s delay.
- **What the pages hold:**
  - 43 have the full description (about 2-15k characters);
  - 15 show only the top card plus LinkedIn's "Seniority level" and "Employment type";
  - 1 (SAIC) has closed.
- **LinkedIn's "Seniority level" is unreliable.** 5 of the 9 jobs it calls "Entry level" are relevant, so the checks ignore it.

Detail checks on the 60 postings (15 not relevant):

| | Not relevant caught | Relevant flagged |
| --- | --- | --- |
| Search card only | 3 of 15 | 0 of 45 |
| With the posting page | 7 of 15 | 0 of 45 |

The four new catches are three stated clearances (Lockheed, PTP, VT Group) and the closed SAIC posting. Apply decisions right on F4's three gold samples:

| | Search cards | Posting pages |
| --- | --- | --- |
| Gemma + detail checks | 24/36 | 26/36 |
| Three tiers + detail checks | 22/36 | 24/36 |

- **The 0 false alarms is optimistic.** The first version flagged 5 relevant jobs, from boilerplate: "full-time or part-time" pay text, a credit "security clearance" check, a California privacy notice, a related-jobs list, and "Senior Data Analyst I". The patterns were fixed against these pages; F1 and F2 still show no false alarms.
- **Still missed:** jobs whose page states no clearance or state limit in plain words (a second Lockheed job, Koniag, Oxley) and jobs in a different specialty, which need judgement.
- **Cost in production:** one page read per LinkedIn posting, against today's limit of 5 reads per run.

**Gemma with the description** (`run_scoring.py --pages`). Gemma's per-job prompt also got each job's description (up to 6,000 characters), its employment type and whether it had closed. That covered 32 of the 36 jobs, 20 of them with a description.

| Sample | fit rank_auc, card only | fit rank_auc, with page | Time, card only | Time, with page |
| --- | --- | --- | --- | --- |
| 1 | 0.83 | 0.75 | 394 s | 794 s |
| 2 | 0.72 | 0.68 | 393 s | 716 s |
| 3 | 0.64 | 0.75 | 402 s | 738 s |
| Mean | 0.73 | 0.73 | | |

- **Ranking did not improve,** and each run took about twice as long.
- **Gemma's decisions got more generous, not sharper.** It never said Do not apply. Several Maybes became Apply, for relevant and not-relevant jobs alike.
- **It did not act on what the pages state.** VT Group's description names a clearance, but the job stayed at 75 and Maybe. Fingerprint's ML accuracy role rose from 60 to 75.
- **The decision totals are unchanged** (Gemma + checks 26/36), because the detail checks already read the same pages.

So the pages are worth fetching for the code checks, not for the model.

### Where this points

- **Extraction:** code for Indeed and LinkedIn listing pages; the 2B, with code choosing the grammar, for single postings and dead pages.
- **Report:** Gemma 4 E4B per-job scoring on the compact list, with code building the whole report. No comparison step.
  - About 7-8 minutes of model time per 12 jobs, plus extraction.
  - Gemma does not fit on an 8 GB cluster node, so this runs on pi5-llm-1.
- **Order:** by Gemma's per-job fit score. Its rank_auc averaged 0.88 (F1), 0.67 (F2) and 0.73 (F4), better than chance on all three.
- **Decisions:** no tested setup is reliable on its own; the best on each fixture still gets 20-33% wrong.
  - The detail checks are a safe override for any setup. With LinkedIn posting pages they catch about half of F4's bad LinkedIn jobs instead of a fifth.
  - The title rule should not be adopted: it helps on F1 and F2 but hurts on F4.
  - A cheaper alternative: present a ranked shortlist with flags from the detail checks ("Remote in California only"), rather than an Apply / Do not apply verdict.
- **Still open:**
  - whether posting pages are worth their page reads in production (for the code checks: Gemma did not judge better with the description);
  - code extraction for listing pages wired into the pipeline;
  - a review of F4's labels;
  - the human 1-5 scores.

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
