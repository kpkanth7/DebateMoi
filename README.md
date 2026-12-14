# DebateMoi 🎭

[Open the Azure portfolio demo](https://debatemoi.ashysea-f14ae463.eastus2.azurecontainerapps.io/). The public demo includes live and sample debates, recovery codes and PDF downloads.

The [older Streamlit demo](https://debatemoi.streamlit.app) may differ from the local FastAPI release.

Enter a motion and watch two speakers make a case, answer each other and close. Jump from the verdict to the quoted passages, save a private recovery code, or export the decision brief and full transcript. Three illustrated sample debates work without keys or model calls.

The main interface lives in `web/`. FastAPI serves it and the Python debate engine on one origin. There is no frontend build step. The Streamlit entry point remains available during the transition.

## How the debate works

Each debate draws two different speaking styles from eight. The styles influence which questions the speakers ask, how they reason and how they sound. Either style can defend either position. The same browser session avoids repeating the previous pair, even with the sides reversed. Repeating a motion can still produce similar arguments.

| Round | What both speakers see | Task |
| --- | --- | --- |
| 1 | Motion and any shared questions | Make independent opening arguments |
| 2 | Both openings | Address the strongest opposing claim and develop the case |
| 3 | Both openings and both rebuttals | Answer the last challenge and weigh the remaining disagreement |

Calls run sequentially. Both sides receive the same completed history for each round. Response labels identify the opposing turn each speaker was asked to address. They cannot certify the quality of the reply.

Most debates use seven model requests. For comparisons detected by keywords or motions containing multiple questions, the app can spend one additional Luna request on two opposing position statements and two shared framing questions. It displays the questions and preserves the original motion. Invalid plans are skipped. This English keyword heuristic can miss ambiguity or trigger unnecessarily.

### What the judge sees

Terra gets the motion, any shared questions, the positions and the full text of all six accepted arguments. The first anonymous label is assigned randomly and the order alternates by round. The request excludes private style instructions, rejected drafts, credentials, recovery information, usage and model identities. A speaker can still reveal stylistic clues through the writing.

Terra scores each side from 1 to 10 for logic (25%), evidence (20%), rebuttal (20%), rhetoric (15%), intellectual honesty (10%) and originality (10%). The app calculates weighted totals out of 100. Equal totals produce a draw. The judge must quote both sides and the app checks each excerpt against the cited turn. This verifies attribution. External claims remain unverified and order bias is still possible. Older transcripts retain their original five-category scoring.

## Run locally

Use Python 3.11 and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/kpkanth7/DebateMoi.git
cd DebateMoi
uv sync --locked
uv run --locked uvicorn api:app --host 127.0.0.1 --port 8000 --no-proxy-headers
```

Open [localhost:8000](http://localhost:8000). Samples, their verdicts and PDF downloads work immediately. For live debates, set `OPENAI_API_KEY` in the environment or a local `.env` and restart. Keep keys out of Git. Paid calls use the shared limits below. For the operator backup, configure `DEEPSEEK_API_KEY` and set `SPEAKER` in [providers.py](providers.py) to `"deepseek-flash"` before restarting. OpenAI credentials remain necessary.

The legacy interface runs with `uv run --locked streamlit run app.py` and supports Streamlit Secrets. For pip installs use the generated `requirements.txt`.

## Reading and recovery

- A live run uses one checkpointed graph step per HTTP request. Keep the original tab open to advance. Refreshing that tab reconnects. Closing it can leave a partial transcript. The API never repeats an uncertain paid step on its own.
- Copy the recovery code before leaving. It grants read-only access, including exports for completed debates. The separate control key stays in the original tab's session storage. Treat both as secrets. Stop takes effect between calls. A request already sent can still be billed.
- The reader offers system, light and dark appearance, links to prior turns and highlighted quotations. Optional personal notes stay in the browser profile and do not change the score.
- Both PDF options begin with the decision, weighted scores and cited exchanges. Long decisions can span pages. The full version appends all accepted arguments. The bundled DM Sans and Source Serif fonts are licensed under the SIL Open Font License in `web/fonts/`. Unsupported characters appear as explicit Unicode codes. Complex-script shaping is limited.

## Models and response limits

The public app uses Luna for both speakers and Terra as judge. Switching to the operator backup affects both speakers on new debates. There is no silent mid-debate switch.

| Role | Model | Request settings |
| --- | --- | --- |
| Default speakers | [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) | 600 completion tokens, reasoning disabled |
| Operator backup | [DeepSeek Flash](https://api-docs.deepseek.com/quick_start/pricing/) | 600 tokens, thinking disabled |
| Judge | [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) | 4,096 completion tokens including reasoning, low effort, strict JSON schema |

Openings and rebuttals target **100–150 words**. Closings target **80–130**. The app rejects turns over **250 words** or 3,200 UTF-8 bytes before they reach the transcript, judge or PDF. Headings count. Hyphenated words and contractions count as one. Han, kana and Thai characters count individually as a conservative approximation.

A token ceiling can cut a response off mid-sentence. The app rejects provider length stops, missing sentence endings, em dashes and oversized turns. Punctuation is a heuristic and cannot guarantee a complete thought. If funds permit, the same speaker gets one shorter rewrite. For a cut-off argument it can see up to 1,600 bytes of its own draft to preserve the point. Only an accepted replacement enters the transcript. Refusals, unknown stop reasons and transport failures receive no automatic retry.

If a speaker cannot finish, the debate stops before judging. Previously accepted turns can be recovered read-only. If the judge times out or cannot supply a valid assessment, the completed transcript remains exportable without a winner.

## Spending controls

[spending.py](spending.py) defines the shared limits for all visitors. Set any limit to zero and restart all workers to block new model requests. The separate visitor allowance is three starts per UTC day. The API hashes the direct peer address. Configure trusted ingress and validate the forwarded client address before public use. The legacy UI uses headers with a session fallback.

| Window | Shared allowance | Reset in UTC |
| --- | ---: | --- |
| Day | $0.25 | Midnight |
| Week | $0.50 | Monday at midnight |
| Month | $1.00 | First day at midnight |

- Before charging a visitor start, the app checks for room for six ordinary turns, any planned framing request and a verdict at conservative ceilings. Concurrent starts or repairs can still consume that room.
- Before each request, SQLite checks all three windows and reserves an estimate under a write lock. It uses prompt bytes, a framing allowance and the maximum output. Active debates keep room for a judge. Two debates may hold slots at once. An idle slot expires after five minutes.
- Each attempt belongs to its UTC dispatch date. Reported usage replaces the reservation, including rejected attempts. Cached input and reasoning are subsets of the totals. Missing usage, interruptions and timeouts retain the full reservation. Reopening a debate makes no model calls.
- Pricing uses standard short-context rates reviewed December 8, 2026. Flash uses peak rates. Unreported OpenAI cache writes use the default [cache write rate](https://developers.openai.com/api/docs/guides/prompt-caching) for uncached input. Review prices and returned model IDs before deployment and after provider changes.

**These are local estimates.** Price changes, provider accounting differences, lost storage and calls made elsewhere can cause bills to differ. Use dedicated provider credentials and provider spending controls where available. The limits exclude hosting and tracing costs.

## Persistence and privacy

FastAPI and the legacy Streamlit interface share a LangGraph workflow with LangChain model clients. The app sends the motion and relevant prior turns to the selected provider, then sends the transcript to OpenAI for judging. Avoid confidential topics.

- `database.db` holds transcripts, graph checkpoints, run status and hashes of access credentials. Anyone with a code can read that debate while its checkpoint exists. Save the code before refreshing. Lost codes cannot be retrieved. Older short session IDs no longer grant access.
- `debate_quota.db` holds visitor allowances, active slots and the model spending ledger. All workers must share the same durable SQLite files and locking semantics. Replacing an ephemeral instance can erase both recovery and spending history. Resolve durable storage before public deployment or scaling across hosts.
- Automatic LangChain and LangGraph content tracing is suppressed during app execution, including when legacy tracing flags are set. Optional LangSmith export is **off by default**. To enable it, set `DEBATE_TRACE_METRICS=true`, `LANGSMITH_API_KEY` and optionally `LANGSMITH_PROJECT`. Existing `LANGCHAIN_API_KEY` and `LANGCHAIN_PROJECT` also work.
- The exporter sends one summary per run with a fresh ID, timing, status and selected attempt metrics such as model, validation outcome, length, token counts and estimated cost in billionths of a dollar. Topics, messages, recovery codes and exception text are excluded. An export failure does not change the debate result.

## Deployment boundary

FastAPI supports Cosmos DB for NoSQL through the optional `azure` dependency group (`uv sync --locked --extra azure`). Set `DEBATE_STORAGE=cosmos`, `COSMOSDB_ENDPOINT` to the HTTPS account endpoint and `COSMOSDB_DATABASE` to the database name. Local development and Streamlit use SQLite by default.

Precreate two containers on shared database throughput. Use `operations` with partition key `/partition` and TTL enabled with no default expiration (`-1`). It stores access hashes, run status, visitor counters and spending reservations. Use `checkpoints` with partition key `/partition_key` and no default expiration. Grant the Container App's managed identity the **Cosmos DB Built-in Data Contributor** role on this database. Disable account-key authentication.

Cosmos writes the spending counters and the associated request reservation in one transaction before contacting a model. The app keeps uncertain charges and blocks paid work when storage is unavailable. Existing SQLite debates and spending history stay in their local files. Before cutover, decide which history to import and prevent any overlapping paid deployments from using independent ledgers on the same provider budget.

On Azure Container Apps, the API derives the allowed hostname from Azure's platform metadata. Use HTTPS ingress with the container listening on port 8080. Keep Uvicorn proxy-header handling disabled so the API can use the client address appended by Azure. The browser advances each step while connected.

Build the release image for Azure's Linux runtime with `docker build --platform linux/amd64 --target production .`. The separate `verification` target includes synthetic models and must run with restricted ingress against a dedicated verification database. The build context excludes local credentials and databases.

Pushes to `main` start the [Test and deploy workflow](.github/workflows/deploy.yml). It runs the Python and Cosmos emulator tests, pushes the production image to GitHub Container Registry and deploys its digest to Azure. The release check exercises HTTPS and Cosmos recovery. GitHub Actions signs in through a federated identity scoped to this Container App. The OpenAI key is stored as an Azure secret and is referenced by the running revision.

## Verification

```sh
uv run --locked python -m unittest discover
uv lock --check
```

The offline suite includes HTTP access controls, duplicate step handling, cancellation and sample consistency. It uses temporary SQLite stores, simulated model responses and intercepted HTTP requests. It covers request serialization, output validation, concurrent reservations, retries, trace privacy, Streamlit recovery and PDF availability. A mirrored transcript test swaps anonymous labels, verifies that a consistent synthetic judge keeps its verdict and detects a deliberately order-biased judge. The suite cannot establish live model access, human perceptions of style, real judge bias or billing accuracy.

The separate Cosmos integration suite uses synthetic debates and a loopback-only [Cosmos emulator](https://learn.microsoft.com/en-us/azure/cosmos-db/emulator-linux) on HTTPS port 18081. Run `uv run --locked --extra azure python -m tests.cosmos_integration PATH_TO_EMULATOR_CA_CHAIN`. It tests persistence across a fresh backend connection, visitor quotas, concurrent reservations and failures before model dispatch. Managed identity and cloud networking need verification on Azure.

After an approved dependency change, update the lock and regenerate the pip pins.

```sh
uv lock
uv export --frozen --no-cache --no-dev --no-hashes --no-emit-project -o requirements.txt
```

## License

MIT
