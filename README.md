# DebateMoi

DebateMoi turns a topic into a debate with a scored verdict. Run three rounds with two anonymous speakers in Default, or choose a two-, four-, or six-person lineup for five rounds in Custom. A separate judge quotes the passages that shaped its decision. Read the full exchange, reopen a saved debate or download it as a PDF.

**[Try the live demo on Azure](https://debatemoi.ashysea-f14ae463.eastus2.azurecontainerapps.io/)** · [View test and deploy runs](https://github.com/kpkanth7/DebateMoi/actions/workflows/deploy.yml)

## Try a debate

1. Open **Should public transit be free?** under **Explore sample debates**. Samples let you try the reader, verdict and exports without a key or a live model call.
2. Read the arguments and reveal the verdict. Follow a cited quotation back to its argument. Export a decision brief or the full transcript as a PDF.
3. For a live run, enter a topic and choose **Start debate** in Default. In Custom, choose **Choose debaters** and fill both teams before starting. Keep the original tab open to advance the rounds. Copy the private recovery code to reopen the saved transcript later.

Azure Container Apps can take a moment to start from zero replicas. If live starts are unavailable or the allowance is exhausted, you can still explore the samples.

## How a live debate runs

![The browser advances a debate over HTTPS. FastAPI and LangGraph run in Azure Container Apps, reserve model spend before calling OpenAI, and use managed identity to save checkpoints and spending records in Cosmos DB.](docs/debate.svg)

- **Speakers.** GPT-6 Luna uses two randomly selected styles in Default and the chosen lineup in Custom. Pro and Con alternate. Each speaker gets the latest opposing speech and a compact record of earlier points from both sides, updated in the same request as the speech. For topics that match the framing heuristic, Luna can suggest shared questions while preserving the original wording. DeepSeek Flash is an operator-selected backup for both sides on new runs.
- **Judging.** GPT-6.1 Terra receives the motion, shared questions and all accepted arguments under anonymous labels. Python verifies the quotes against the cited turns and calculates the weighted totals. The rubric covers logic (25%), evidence (20%), rebuttal (20%), rhetoric (15%), intellectual honesty (10%) and originality (10%). Claims can still be false and scores can vary with argument order.
- **Validation and recovery.** Openings and rebuttals target 100–150 words. The app rejects speeches above 250 words, over its byte limit, or marked as cut off. A retryable turn can get one shorter rewrite if budget permits. Each accepted step is checkpointed. The original tab reconnects after a refresh and the recovery code gives read-only access from another tab. New hosted debates expire 30 days after they start. If judging fails after all arguments finish, the complete transcript can still be exported.

## How a push reaches Azure

![A push to main runs Python and Cosmos emulator tests. After they pass, GitHub Actions publishes the production image to GitHub Container Registry and requests an Azure Container Apps revision through OIDC. Azure pulls the image by digest.](docs/release.svg)

- **Release path.** The workflow tests with synthetic model responses and a Cosmos emulator, then builds and publishes a Linux container. If the push is still current on `main`, the deploy job updates the Container App by image digest and waits for the target revision. It checks the HTTPS home page and verifies that Cosmos-backed recovery rejects an unknown code. [Workflow](.github/workflows/deploy.yml) · [Release script](deploy/azure_release.py)
- **Permissions.** GitHub uses a federated identity scoped to the Container App. The app uses a separate managed identity scoped to the Cosmos database. The OpenAI key is an Azure Container Apps secret referenced by the running app.
- **Costs.** Production uses Container Apps Consumption with scale-to-zero and Cosmos DB for NoSQL free tier. The app enforces shared estimated model limits of **$0.25/day, $0.50/week and $1/month** (UTC), plus three visitor starts per UTC day. Cosmos records spending reservations before dispatch and retains the full reservation when usage is unknown. These estimates can differ from provider billing and cover this app's model requests. [Spending logic](spending.py) · [Cosmos storage](cosmos_storage.py)

## Run locally

Use Python 3.11 and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/kpkanth7/DebateMoi.git
cd DebateMoi
uv sync --locked
uv run --locked uvicorn api:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Open [localhost:8000](http://localhost:8000). FastAPI serves the HTML, CSS and JavaScript from the same origin without a frontend build. Local runs use SQLite. Samples and PDF exports work immediately. For live debates, set `OPENAI_API_KEY` in your environment or ignored local `.env`, then restart. Keep recovery codes private and avoid confidential topics. Live topics and relevant arguments are sent to the providers and saved for recovery.

## Verify locally

```sh
uv run --locked python -m unittest discover
uv lock --check
```

The offline tests cover access controls, duplicate requests, cancellation, output validation, spending reservations, PDF exports and trace privacy. The Cosmos integration tests cover recovery across backend connections, quotas and concurrent reservations. Automated checks use synthetic debates. [CI results](https://github.com/kpkanth7/DebateMoi/actions/workflows/deploy.yml)

<details>
<summary>Storage, observability and deployment details</summary>

- **Local storage.** `database.db` holds transcripts, graph checkpoints and hashed access credentials. `debate_quota.db` holds visitor counters, active slots and spending reservations. SQLite history stays local when changing the backend to Cosmos DB.
- **Cosmos storage.** Install with `uv sync --locked --extra azure` and set `DEBATE_STORAGE=cosmos`, `COSMOSDB_ENDPOINT` (HTTPS) and `COSMOSDB_DATABASE`. Precreate `operations` with partition key `/partition` and `checkpoints` with partition key `/partition_key`. Enable item-level TTL on both containers with default `-1`. Grant the app identity Cosmos DB Built-in Data Contributor scoped to that database and disable account-key authentication.
- **Tracing.** Content tracing is suppressed during app execution. Optional LangSmith metrics are disabled by default. To enable timing, outcome, token and spend metrics, set `DEBATE_TRACE_METRICS=true`, `LANGSMITH_API_KEY` and optionally `LANGSMITH_PROJECT`. The export excludes topics, arguments, recovery codes and exception text.
- **Containers.** Build the release with `docker build --platform linux/amd64 --target production .`. The production API listens on port 8080 behind Azure-managed HTTPS ingress, with Uvicorn proxy header handling disabled. The synthetic-model `verification` target requires restricted ingress and a separate verification database.
- **Cosmos tests.** Start the [Cosmos Linux emulator](https://learn.microsoft.com/en-us/azure/cosmos-db/emulator-linux) on loopback HTTPS port 18081 and run `uv run --locked --extra azure python -m tests.cosmos_integration PATH_TO_EMULATOR_CA_CHAIN`.

</details>

<details>
<summary>Legacy Streamlit and dependency maintenance</summary>

Run the legacy interface with `uv run --locked streamlit run app.py`. It also supports Streamlit Secrets. To use the DeepSeek speaker backup, set `SPEAKER` in [providers.py](providers.py) to `"deepseek-flash"` and configure `DEEPSEEK_API_KEY`. OpenAI credentials are still required for judging.

After an approved dependency change, run `uv lock` and regenerate the pip pins with `uv export --frozen --no-cache --no-dev --no-hashes --no-emit-project -o requirements.txt`. Bundled font licenses are in [web/fonts](web/fonts).

</details>
