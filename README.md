# JobFit AI

JobFit AI reads a candidate's CV and job preferences, searches the web for matching job postings, and writes a ranked Markdown job-fit report. The search and the report are done by small local models (Qwen3.5 4B and 2B) served by llama.cpp, driven by the OpenAI Agents SDK, with web search and page fetching through OpenSERP.

It runs as a scheduled service on a home **k3s cluster of Raspberry Pis**:
- a **Kubernetes CronJob** runs a search every 4 hours and stores the results in a SQLite database;
- a small always-on **Gradio web app** lets you update your CV and preferences and browse the latest and past reports;
- an in-cluster **Tekton pipeline** builds and deploys it on every push to `main`.

The models run on a separate Raspberry Pi 5 (pi5-llm-1) outside the cluster.

For how a run works phase by phase, with the prompts and models used, see [docs/how-jobfit-works.md](docs/how-jobfit-works.md). For the model comparisons and test results, see [docs/model-test-plan.md](docs/model-test-plan.md).

## Layout

```
jobfit/    shared library: CV reading, prompts, agents and tools, report checking, DB access
worker/    CronJob entrypoint (python -m worker.main): one run, results written to SQLite
web/       always-on Gradio app (python -m web.app): edit the profile, browse reports
k8s/       Kubernetes manifests for the jobfit namespace
tekton/    Tekton pipeline, tasks and trigger that build the image and deploy it
bench/     model and pipeline test bench (not part of the service; see the test plan)
docs/      how the service works, and the model test plan
```

`worker` and `web` are packaged in the **same container image** with different entrypoints, and both mount the same PVC-backed SQLite database, so a profile saved in the web app is used by the next scheduled run.

### Data flow

1. In the web app, upload a CV PDF, enter job preferences and click **Save Profile**. They're stored in the `profile` table (one row: this is a single-user app).
2. Every 4 hours, the `jobfit-worker` CronJob starts a pod. It loads the profile and runs the search agent (Qwen3.5-4B), then the report writer (Qwen3.5-2B). It checks the report against what the run actually saw, and saves the run, the parsed job entries and every search result and page read.
3. The web app's **Latest Report** and **History** tabs read straight from the same database.

## Configuration

Settings are environment variables, set in production by [k8s/configmap.yaml](k8s/configmap.yaml). The model variables are named `OLLAMA_*` for historical reasons. Any OpenAI-compatible server works; production uses llama.cpp's `llama-server`.

| Variable | Production value | Default when unset |
| --- | --- | --- |
| `OLLAMA_BASE_URL` | `http://pi5-llm-1:8080/v1` | `http://host.docker.internal:11434/v1` |
| `OLLAMA_MODEL` (search agent) | `Qwen3.5-4B-Q4_K_M` | `qwen3:8b` |
| `OLLAMA_REPORT_MODEL` (report writer) | `Qwen3.5-2B-Q4_K_M` | same as `OLLAMA_MODEL` |
| `OPENSERP_BASE_URL` | `http://openserp.openserp.svc.cluster.local:80` | `https://openserp.broken-top.com` |
| `DB_PATH` | `/data/jobfit.db` | `jobfit.db` |

Run limits (searches, page reads, output tokens, timeouts) are constants in [jobfit/config.py](jobfit/config.py).

## Local development

Install the dependencies (the versions pinned in the [Dockerfile](Dockerfile)):

```bash
pip install gradio==6.33.0 openai==3.65.0 openai-agents==0.26.2 pypdf==7.3.0 requests==2.34.2
```

Run a model server with an OpenAI-compatible API. With llama.cpp in router mode, serving the GGUF files in a folder:

```bash
llama-server --models-dir /path/to/models --models-max 2 --port 8080 -c 32768
export OLLAMA_BASE_URL="http://localhost:8080/v1"
export OLLAMA_MODEL="Qwen3.5-4B-Q4_K_M"
export OLLAMA_REPORT_MODEL="Qwen3.5-2B-Q4_K_M"
```

Ollama also works: point `OLLAMA_BASE_URL` at `http://localhost:11434/v1` and set the model names it uses.

JobFit also needs an [OpenSERP](https://github.com/karust/openserp) instance that serves `GET /extract` (version 0.8.22 or later). Start one locally with Docker:

```bash
docker run --rm -p 127.0.0.1:7000:7000 karust/openserp:latest serve -a 0.0.0.0 -p 7000
export OPENSERP_BASE_URL="http://localhost:7000"
```

The SQLite database is created at `jobfit.db` in the working directory unless `DB_PATH` is set.

### Run the web app

```bash
python -m web.app
```

Open `http://127.0.0.1:7860`, go to the **Profile** tab, upload a CV PDF, enter job preferences and click **Save Profile**.

### Run the worker once

```bash
python -m worker.main
```

This reads the saved profile, runs the agents once and stores the result. Reopen the web app's **Latest Report** or **History** tab to see it.

## Deploying to k3s

The manifests assume a k3s cluster with:
- Tekton Pipelines and Tekton Triggers installed;
- the shared registry at `registry.registry.svc.cluster.local:5000`;
- OpenSERP in the `openserp` namespace;
- a Longhorn StorageClass named `longhorn-fast` for the data volume.

The registry and OpenSERP are deployed from the k3s infrastructure manifests, not from this repo.

1. Apply the base resources:

   ```bash
   kubectl apply -f k8s/namespace.yaml
   kubectl apply -f k8s/pvc-data.yaml -f k8s/configmap.yaml -f k8s/secret.yaml
   kubectl apply -f k8s/service-web.yaml -f k8s/ingress-web.yaml
   ```

2. Let CoreDNS resolve the model server, which is a LAN box outside the cluster. Read the comment in [k8s/coredns-hosts-patch.yaml](k8s/coredns-hosts-patch.yaml) first: it replaces the whole `coredns` ConfigMap.

   ```bash
   kubectl apply -f k8s/coredns-hosts-patch.yaml
   kubectl -n kube-system rollout restart deployment coredns
   ```

3. Apply the Tekton pipeline and trigger:

   ```bash
   kubectl apply -f tekton/rbac.yaml -f tekton/pvc-workspace.yaml
   kubectl apply -f tekton/task-git-clone.yaml -f tekton/task-kaniko-build.yaml -f tekton/task-deploy.yaml
   kubectl apply -f tekton/pipeline-build-deploy.yaml
   kubectl apply -f tekton/trigger.yaml
   ```

   The trigger builds on every push to `main`, through a GitHub webhook and a shared EventListener. Its comments explain the GitHub side.

4. The web Deployment and worker CronJob refer to an image that doesn't exist yet, so build it first, then apply them:

   ```bash
   kubectl create -f tekton/pipelinerun-template.yaml
   kubectl apply -f k8s/deployment-web.yaml -f k8s/cronjob-worker.yaml
   ```

5. Start a run by hand to check everything before the schedule does:

   ```bash
   kubectl create job --from=cronjob/jobfit-worker jobfit-worker-manual-1 -n jobfit
   ```

6. Open the web app at `https://jobfit.broken-top.com` (the host in `k8s/ingress-web.yaml`).

After that, every push to `main` rebuilds the image and redeploys the web Deployment and worker CronJob.

### Notes for the Raspberry Pi environment

- Everything in `jobfit/`, `worker/` and `web/` uses pure-Python dependencies with arm64 wheels. The image builds on `python:3.13-slim`.
- A run takes about 12 minutes with the 4B and 2B models on a Pi 5: about 3 for the search and 9-10 for the report. The CronJob's `activeDeadlineSeconds` (90 minutes) and the per-request timeout in `jobfit/config.py` leave room for slow runs.
- `k8s/pvc-data.yaml` is `ReadWriteOnce`, so the worker CronJob has a pod-affinity rule that puts it on the web pod's node. ReadWriteMany over Longhorn is not used, because SQLite's WAL mode is unsafe on it.
