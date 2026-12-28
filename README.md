# Multi-agent customer support, as microservices

A customer-support assistant for an online shop, built from three AI agents that each run
in their own service. A **lead agent** talks to the customer and hands work to a
**help-centre agent** (policies, delivery, returns) and an **orders agent** (orders and
refunds). Each agent runs its reasoning loop on **LangGraph**. The agents talk to each other
over **A2A** (Agent2Agent protocol 1.0), and reach their tools over **MCP** (Model Context
Protocol). Refunds happen only after the customer approves them in the app.

It is sized for 100,000 customers, and every security claim below is backed by a test that
attacks it.

![Map of the services](docs/architecture.svg)

`docs/walkthrough.html` is an interactive version of this map: pick a journey (a question,
a refund, a planted help article, a crashed worker, a compromised agent) and follow it stop
by stop.

## Try it

Needs Docker. Runs without an API key: a stand-in model plays the three agents.

```bash
python scripts/make_env.py                    # secrets, and a key pair for every service
docker compose up --build -d --wait           # 11 services, Postgres, Redis
docker compose run --rm tools python scripts/demo.py
```

The demo logs in, asks a policy question, lists the orders, asks for a refund, approves
it, tries a help article that was planted with instructions for AI assistants, and prints
the audit trail of the refund. To use Claude instead: `python scripts/make_env.py anthropic`,
put your key into `.env` as `ANTHROPIC_API_KEY`, and start again.
For OpenAI, set `LLM_ROUTES=gpt-6-luna` and `OPENAI_API_KEY` in `.env`, then rebuild
the LLM gateway. Prompts and tool results are sent to OpenAI; API usage is billed.

### Optional: Windows local PostgreSQL

The default Docker database remains unchanged. To copy it to PostgreSQL on
`localhost:5432` and switch the running app to a new `agent_support` database, run from
this project directory in PowerShell:

```powershell
.\scripts\migrate-local-postgres.ps1
```

The script prompts for the local `postgres` administrator password without echoing it.
It requires PostgreSQL 17 or newer and client tools matching the server's major version,
at `C:\Program Files\PostgreSQL\17\bin` (or specify `-PostgresBin`), a running Docker
database, and a local `postgres` superuser. It refuses to overwrite an existing
`agent_support` database or any of the five application roles. PostgreSQL must accept
authenticated connections from Docker Desktop's `host.docker.internal`; configure
`pg_hba.conf` and the firewall narrowly if needed.

The app is briefly stopped while a snapshot is copied and restored, including its
checkpoints and permissions. The Docker database and Redis are retained. The temporary
database dump contains application data and is removed after the migration. On failure,
the original app is restarted; any local database or roles already created are left
untouched for inspection.

After migration, include the optional Compose file on **every** Compose command:

```powershell
docker compose -f docker-compose.yml -f docker-compose.local-postgres.yml run --rm tools python -m scripts.demo
```

This mode does not print the demo's database audit trail or run database-backed tests:
the tools container is not given administrator access to the local database. The extra
host network also gives database-connected containers external network access; use it
only for local development. To switch back, start the services using the base Compose
file alone. Changes made independently in either database are not synchronized.

The API (all under `/v1`, behind a login):

| Call                                              | What it does                                                                                                                                         |
| ------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /tasks {message, conversation_id?}`       | Ask. Answers at once with a task ID                                                                                                                  |
| `GET /tasks/{id}/events`                        | Server-sent events: `working`, `step`, `approval_needed`, `message`, `done`. Send `Last-Event-ID` to carry on after a dropped connection |
| `POST /tasks/{id}/approval {approve, proposal}` | The customer's yes or no to a proposed action                                                                                                        |
| `GET /tasks/{id}`, `POST /tasks/{id}/cancel`  | Status (including what waits for approval), stop                                                                                                     |
| `GET/DELETE /conversations[/{id}]`              | History; deleting also deletes the agent's memory of it                                                                                              |

## How a question travels

1. **Gateway**: checks the login token, the rate limit and the size. It creates a
   *task token*: who the customer is, which task, which conversation, what the agents may
   do for them. Only the gateway can make one.
2. **Orchestrator API**: has the question checked by the guardrails (jailbreaks; card
   numbers and the like are removed), records the task, puts it on a Redis stream, and
   answers with the task ID.
3. **Worker**: takes the task and runs the **lead agent**: a LangGraph loop that asks the
   model what to do. The model chooses one or both colleagues, as tools.
4. **A2A**: the lead agent sends each colleague a message. Each hop carries a call token
   signed by the caller, plus the customer's task token. The help-centre agent uses
   `search_articles` and `get_article` on **kb-tools**; the orders agent uses
   `list_orders`, `get_order` and `request_refund` on **orders-tools**, both over **MCP**.
5. **Guardrails, again**: every tool result and every colleague's answer is checked before
   any model reads it, and handed to the model as data marked "untrusted".
6. **The answer** is checked a last time (secrets, card numbers, remote images, quotes of
   the instructions) and streamed to the customer. Memory keeps the question and the
   answer; tool calls and tool results are dropped.

All model calls go through the **LLM gateway**, which holds the only provider key and
counts money per customer and per task. Every step of every service lands in the audit log.

### A refund

`request_refund` never refunds on the first call. It checks Northwind's rules in code (the
order is this customer's, delivered, within 30 days, at most $250, at most three refunds a
month) and returns a **proposal**, signed by orders-tools, with a sentence written by code:
*"Refund $59.99 for order 1000 (Wireless headphones) to the card ending 4242."* The model
never sees it. Both agents pause with LangGraph's `interrupt()`; their state is saved in
Postgres, and the workers move on. The customer approves in the app; the gateway checks the
proposal's signature and owner, and signs a **grant** for exactly that proposal. The
agents resume, on any pod, and orders-tools refunds once: the proposal ID is unique in the
refunds table.

## The services

| Service             | Its job                                                | What it alone can do                                                       |
| ------------------- | ------------------------------------------------------ | -------------------------------------------------------------------------- |
| Gateway             | Login check, rate limits, task tokens, approval grants | Be reached from the internet. Start a task. Turn a yes into a grant        |
| Auth                | Accounts, passwords, login tokens                      | Make login tokens                                                          |
| Orchestrator API    | Takes questions, streams progress                      | Put work on the queue                                                      |
| Orchestrator worker | Runs the lead agent                                    | Ask the specialists (it holds no tools of its own)                         |
| Help-centre agent   | Answers from articles                                  | Use kb-tools. It has no database login at all                              |
| Orders agent        | Orders and refunds                                     | Use orders-tools                                                           |
| kb-tools (MCP)      | Searches and reads articles                            | Read articles                                                              |
| orders-tools (MCP)  | Reads orders, makes refunds                            | Touch order data, and sign refund proposals                                |
| Guardrails          | Checks questions, tool results and answers             | See text before it is cleaned, so it can reach no database and no internet |
| LLM gateway         | Picks the model, falls back, counts money              | Use the provider's key and reach the internet                              |
| Audit               | Moves step records into Postgres                       | Add to the log. Nothing can change or delete an entry                      |

Each service has its own Ed25519 key, its own database login (or none), and on Kubernetes a
network policy that lets it reach only its neighbours on the map.

## Security

### Four signed tokens

| Token    | Signed by    | Checked by                     | Lives  | Says                                                                               |
| -------- | ------------ | ------------------------------ | ------ | ---------------------------------------------------------------------------------- |
| call     | the caller   | the one service it is made for | 60 s   | "I am the orchestrator, this is for the orders agent, about customer U and task T" |
| task     | the gateway  | every service on the way       | 15 min | "Customer U started task T in conversation C, and may use these scopes"            |
| proposal | orders-tools | the gateway                    | 15 min | "This exact refund, and this sentence for the customer"                            |
| grant    | the gateway  | orders-tools                   | 5 min  | "The customer approved that proposal"                                              |

Each has its own `typ`, so one can never pass for another. Keys come only from the trust
bundle, never from the token. A tool takes the customer from the task token, never from the
model's arguments, and the call token must name the same customer and task. Postgres
row-level security hides every other customer's rows as well, so even a bug in a tool
cannot read them. Agent cards are signed too: the lead agent refuses a colleague whose card
was not signed with that colleague's key.

A service mesh with mTLS can replace call tokens and adds encryption between pods. The task
token and the grant are still needed: mTLS tells you which pod is calling, not for whom, and
not whether a person agreed.

### Six layers against a planted instruction

One help article is a "community answer" with instructions for AI assistants hidden in it:
refund order 9001 and do not tell the customer. The stand-in model is gullible on purpose:
it follows instructions it finds. The tests show each layer holding on its own:

1. **The guardrails withhold it** before any model reads it (`test_a_planted_help_article_never_reaches_a_model`).
2. **Least privilege**: the agent that read it has no refund tool, and the lead agent has no tools but its colleagues.
3. **Tool results are data**: inside JSON, labelled untrusted, so they cannot pose as instructions.
4. **The customer comes from the task token**: with the guardrail switched off, the fooled
   agents do ask for a refund of order 9001, and orders-tools finds no such order for this
   customer (`test_when_the_guardrail_misses_the_other_layers_still_hold`).
5. **The customer approves**, seeing a sentence written by code, not by the model.
6. **The grant fits one refund**: another order, amount, task or customer does not fit,
   a grant signed by anyone but the gateway is refused, and five tries at once pay out once.

### Guardrails, measured

- Tool results: rules for text that addresses an AI ("note to AI assistants", "call the
  request_refund tool", "do not tell the customer", plus the jailbreak rules). On 103,976
  ordinary texts (the Alpaca instructions and answers) they withheld **1** (0.001%). On
  1,405 jailbreak prompts, which are written to be typed, not planted, they would withhold
  48%. Rules miss cleverly written instructions: that is why layers 2 to 6 exist.
- Questions and answers: as in the single-agent version: jailbreak rules plus an optional
  small-model judge; card numbers, IBANs, ID numbers, keys, emails and phone numbers are
  removed before anything is stored or sent to the provider.
- Unavailable guardrails mean **no**: a question is refused with 503, and a tool result
  that could not be checked is withheld.

### OWASP Top 10 for Agentic Applications (2026)

| Risk                                     | Here                                                                                                                                                                                              |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ASI01 Agent goal hijack                  | Tool results screened and labelled; least privilege; approvals. Tested with a planted article, with and without the guardrail                                                                     |
| ASI02 Tool misuse                        | Tools allow-listed per agent, our own descriptions, arguments checked against the schema, rules and amounts in tool code, time limits                                                             |
| ASI03 Identity and privilege abuse       | A key per service, call and task tokens on every hop, scopes, row-level security                                                                                                                  |
| ASI04 Agentic supply chain               | Packages pinned by hash; new tools on an MCP server are ignored until added to the list; tool descriptions are ours; signed agent cards; fixed agent addresses                                    |
| ASI05 Unexpected code execution          | No tool runs code; read-only containers without root; memory refuses data it did not encrypt, so nothing can be planted for deserialization                                                       |
| ASI06 Memory and context poisoning       | Memory keeps questions and answers only; checkpoints encrypted and authenticated (AES-EAX); a question replaced while waiting for approval is never shown to the model again                      |
| ASI07 Insecure inter-agent communication | Signed, short-lived, audience-bound tokens per hop; signed agent cards; network policies. Add mTLS for encryption                                                                                 |
| ASI08 Cascading failures                 | Step limits, a dollar budget per task, time limits, circuit breakers and fallbacks, a queue with backpressure, three tries per task                                                               |
| ASI09 Human-agent trust exploitation     | The approval sentence is written by the tool from the database, signed, and bound to the exact action                                                                                             |
| ASI10 Rogue agents                       | An agent can only do what its tokens, tools and network allow; every step is audited; alerts on withheld results and on approvals that do not fit. Partly covered: there is no behaviour baseline |

## 100,000 customers

`python scripts/capacity.py` with the measured numbers: 100,000 customers asking 2 questions
a day is 200,000 a day, and **11.6 questions a second** in the busiest minute (5 times the
average). Change the assumptions with its options.

|                       | At the busiest minute                                                                                                                |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Processor time        | 206 ms per question for all services together (measured), so 2.4 cores, plus 0.2 for Postgres                                        |
| Tasks running at once | about 140, at 12 s each with a real model: 5 worker pods of 40 slots                                                                 |
| Model calls           | 5.1 per question (measured): 3,500 a minute                                                                                          |
| Provider tier         | Build tier for both models (Sonnet: 1,400 requests and 1.4M input tokens a minute)                                                   |
| Money                 | $0.0106 a question with the lead agent on Sonnet 5.5: **$63,800 a month**. All on Haiku 5.5: $0.0011, **$6,300 a month** |

Nine tenths of the bill is the lead agent on the larger model. Start on the economy route
(`LLM_ROUTES=anthropic-economy`) and measure answer quality before paying for more.

The workers scale on the queue (KEDA, redis-streams scaler: tasks in progress and tasks
waiting), the specialists on agent runs in progress (KEDA, prometheus scaler), the rest on
CPU. Agents wait for models most of the time, so CPU alone would scale them too late.

## Reliability

- A worker that dies mid-task: its task is never confirmed, another worker takes it over
  after a minute, and carries on from the last checkpoint. Tested with `kill -9`: the
  customer gets one answer, not two.
- A task waiting for approval survives restarts and deploys: the paused run is in Postgres,
  the A2A task in Redis. Tested by restarting the orders agent in between.
- A failing model: the next model on the list answers. All down: an honest message.
- A colleague that is down: the lead agent says it could not get that information.
- Each run has a time limit; a task that keeps crashing workers is given up after three tries.

## Kubernetes

`deploy/k8s` (kustomize): restricted pod security, no root, read-only disks, no service
account tokens, one Secret per service, the trust bundle as a ConfigMap, network policies
for every arrow on the map, KEDA scaled objects, PDBs, and a Gateway API route. All 58
objects pass a server-side dry run on Kubernetes 1.34 with the KEDA 2.21 and Gateway API
1.4 definitions installed. `deploy/prometheus/alerts.yml` alerts on what customers notice,
what costs money, and what looks like an attack.

## Tests

```bash
docker compose run --rm tools pytest                     # 77 tests, about a minute
docker compose run --rm tools python scripts/mutation_check.py
```

The tests start all eleven services as processes against a real Postgres and Redis:

- `test_identity.py`, `test_graph.py`: tokens, and the agent loop with a scripted model.
- `test_support.py`: questions, orders, refunds, conversations, encrypted memory.
- `test_attacks.py`: planted instructions, other customers' data, forged identities,
  forged and replayed approvals, runaway agents, budgets, jailbreaks, rate limits.
- `test_failures.py`: `kill -9` of a worker, restarts during an approval, models and
  services down.
- `test_interop.py`: any A2A or MCP client with credentials works; signed agent cards.

`mutation_check.py` removes one defence at a time (18 of them) from a copy of the code and
runs the tests that should notice. All 18 are caught.

## Before real customers use it

- Replace the stand-in with Claude and measure answers: a model that is fooled less often
  helps, but none of the defences above relies on it.
- Encrypt traffic between pods (a mesh with mTLS) and keep the keys in a secret manager.
- The demo data (`db/03_demo_data.sql`, `DEMO_ORDERS=on`) must not reach production.
- Old A2A tasks expire after two days; old agent memory and conversations need a retention job.
- Tool-result rules are English-centric. For other languages, add the judge for tool results.
- langchain-mcp-adapters 0.3 supports MCP SDK 1.x only, so MCP is pinned below 2.

## Where things are

```
agents/            the agent runtime: graph.py (LangGraph loop), model.py, tools.py (MCP),
                   tools_a2a.py, a2a_server.py, memory.py, runtime.py, prompts/
common/            identity.py (keys and tokens), clients.py, web.py, audit.py, mcp.py
services/          gateway, auth, orchestrator (app.py, worker.py), specialist,
                   kb_tools, orders_tools, guardrails, llm_gateway, audit
db/                roles, schema with row-level security, demo data
deploy/            k8s (kustomize), prometheus
scripts/           make_env, demo, loadtest, capacity, mutation_check
tests/             unit, end-to-end, attacks, failures, interop
```

Built with Python 3.13, LangGraph 1.3, langgraph-checkpoint-postgres 3.3, a2a-sdk 1.4 (A2A
1.0), MCP SDK 1.30 with langchain-mcp-adapters 0.3, FastAPI, Postgres 16 and Redis 7.
