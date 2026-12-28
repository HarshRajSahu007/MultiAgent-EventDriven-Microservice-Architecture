# Follow a question through three agents

Customer support for an online shop, for 100,000 customers. A lead agent hands work to a help-centre agent and an orders agent, each in its own service. Pick a journey and see who checks what, who may do what, and what stops an attack.

### What travels here

```
{"action": "allow", "findings": {}}
```

1. Ada asks how long delivery takes. The gateway checks her login, her rate and the size, then signs a task token: who she is, which task, what the agents may do for her. Only the gateway can make one.
2. The orchestrator API records the task and answers at once. Ada follows the progress as server-sent events, and can come back to them after a dropped connection.
3. The guardrails read the question first: jailbreak patterns, and card numbers or keys, which are removed before anything is stored or sent to a model.
4. The task waits on a Redis stream until a worker takes it and runs the lead agent: a LangGraph loop of model, tools, model.
5. The lead agent asks its model what to do. The LLM gateway pays from Ada’s daily budget and from this task’s: at most $0.05 for one question.
6. A2A: the lead agent sends the help-centre agent a message, with a call token signed by the orchestrator and Ada’s task token. The help-centre agent checks both, and that they agree.
7. MCP: the help-centre agent searches the articles and reads the best one. Only the tools on its own list exist for it, described in its own words.
8. Every tool result, and every colleague’s answer, is checked by the guardrails before a model reads it, and handed over as data marked untrusted.
9. One last check of the answer, then it reaches Ada. The lead agent’s memory keeps her question and the answer, and drops the tool traffic.

## Each service can do one thing that the others cannot

So a break-in at one service opens one row of this table, not all of them. Each has its own key, its own database login or none, and on Kubernetes a network policy that lets it reach only its neighbours on the map.

| Service           | Its job                                                          | What it alone can do                                                            |
| ----------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------------------- |
| Gateway           | Login check, rate limits, task tokens, approval grants           | Be reached from the internet. Start a task. Turn a customer’s yes into a grant |
| Orchestrator      | An API that takes questions, and workers that run the lead agent | Ask the specialists. It has no tools of its own and cannot see orders           |
| Help-centre agent | Answers from help articles                                       | Use kb-tools. It has no database login at all                                   |
| Orders agent      | Orders and refunds                                               | Use orders-tools                                                                |
| orders-tools      | An MCP server over the orders database                           | Touch order data, and sign refund proposals                                     |
| kb-tools          | An MCP server over the articles                                  | Read articles                                                                   |
| Guardrails        | Checks questions, tool results and answers                       | See text before it is cleaned, so it can reach no database and no internet      |
| LLM gateway       | Picks the model, falls back, counts money                        | Use the provider’s key and reach the internet                                  |
| Auth, Audit       | Accounts; the log of every step                                  | Make login tokens; add to a log nobody can change                               |

## Four signed tokens say who, for whom, and with whose yes

Inside the network, “the request came from a pod” proves nothing: an agent that read a poisoned page is inside too. So every hop carries short Ed25519-signed tokens, and every service checks them itself.

| Token            | Signed by, checked by                       | What it stops                                                                                                               |
| ---------------- | ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| call, 60 s       | The caller; the one service it was made for | Any service calling another it should not. A token made for one service opens no other                                      |
| task, 15 min     | The gateway; every service on the way       | An agent acting for someone else: tools take the customer from this token, never from the model, and it must match the call |
| proposal, 15 min | orders-tools; the gateway                   | A model describing one thing and doing another: the sentence the customer approves is written by code                       |
| grant, 5 min     | The gateway; orders-tools                   | Refunds without a yes, and replays: it fits one order, one amount, one task, and pays out once                              |

## Tested by attacking it

The stand-in model in the tests is gullible on purpose: it follows instructions it finds in tool results. So the tests show the defences holding without the model’s help.

**77** tests, run against all eleven services as real processes

**18 of 18** defences removed one at a time were noticed by a test

**1** of 103,976 ordinary texts was withheld by the tool-result check

### A planted article, with the guardrail off

The fooled agents do ask for a refund of someone else’s order. orders-tools takes the customer from the task token, finds no such order, and refunds nothing.

### A crashed worker

`kill -9` on the worker mid-task: another worker takes the task over from its last checkpoint, and the customer gets one answer, not two.

## The ten agent risks, and where each is handled

The list is the [OWASP Top 10 for Agentic Applications 2026](https://genai.owasp.org/2025/12/09/owasp-top-10-for-agentic-applications-the-benchmark-for-agentic-security-in-the-age-of-autonomous-ai/).

| Risk                                     | Status  | How                                                                                                                                                                          |
| ---------------------------------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ASI01 Agent goal hijack                  | Covered | Tool results are screened and handed over as untrusted data; least privilege; a person approves every refund. Tested with a planted article, with and without the guardrail. |
| ASI02 Tool misuse                        | Covered | Tools allow-listed per agent with our own descriptions; arguments checked against the schema; rules and amounts in tool code; a time limit on each call.                     |
| ASI03 Identity and privilege abuse       | Covered | A key per service; call and task tokens on every hop; scopes; row-level security in Postgres.                                                                                |
| ASI04 Agentic supply chain               | Covered | Packages pinned by hash. A new tool on an MCP server is ignored until it is added to the agent’s list. Agent cards are signed; agent addresses are fixed.                   |
| ASI05 Unexpected code execution          | Covered | No tool runs code. Containers are read-only, without root. Agent memory refuses data it did not encrypt itself, so nothing can be planted for loading.                       |
| ASI06 Memory and context poisoning       | Covered | Memory keeps questions and answers, not tool results. Checkpoints are encrypted and authenticated. A replaced question is never shown to a model again.                      |
| ASI07 Insecure inter-agent communication | Reduced | Signed, short-lived tokens bound to one receiver; signed agent cards; network policies. The traffic itself is not encrypted: add mTLS.                                       |
| ASI08 Cascading failures                 | Covered | Step limits, a budget per task, time limits, circuit breakers and fallbacks, a queue with backpressure, three tries per task.                                                |
| ASI09 Human-agent trust exploitation     | Covered | The customer approves a sentence written by the tool from the database, signed and bound to the exact action.                                                                |
| ASI10 Rogue agents                       | Reduced | An agent can do only what its tokens, tools and network allow, and every step is audited. There is no baseline of normal behaviour yet.                                      |

## 100,000 customers is a model-bill question

**11.6** questions a second in the busiest minute

**5.1** model calls per question, measured

**140** tasks running at once: five worker pods

### AI cost per month, depending on the model of the lead agent

Every agent on Claude Haiku 5.5 **$6,300**

Lead agent on Claude Sonnet 5.5, the others on Haiku **$63,800**

- ### What gives out first: the provider’s limit

  3,500 model calls a minute at the busiest minute. Both models fit Anthropic’s Build tier; more pods do not help against that limit.
- ### Workers scale on the queue

  Agents wait for models most of the time, so processor load would add pods too late. KEDA watches tasks waiting and tasks in progress.
- ### A budget per question

  The LLM gateway stops any one question at $0.05, about five times a normal one. A loop runs out of money, not the month’s budget.
- ### Servers come last

  206 ms of processor time per question over all services: 2.4 cores at the busiest minute, plus 0.2 for Postgres.

Assumes 2 questions per customer per day, a peak of five times the average, and 12 seconds per question with a real model. Processor time and model calls were measured with 285 questions at about two a second. Change any number in `scripts/capacity.py`.

## Three pieces of code worth reading first

After these, open `agents/graph.py` from the top: it is the loop all three agents run.

### How an agent waits for a customer’s yes

The proposal never reaches the model. interrupt() saves the whole graph in Postgres; the run continues on any pod when the answer comes. A yes without the gateway’s grant counts as a no.

`agents/graph.py`

```
async def approval(state: State, runtime: Runtime[RunContext]) -> dict:
    run = runtime.context
    CURRENT.set(run)
    held = state["held"]
    # Everything above this line runs again on resume, so it must have no side effects.
    answer = interrupt(
        {
            "summary": held["summary"],
            "proposal": held["proposal"],
            "expires_at": held.get("expires_at"),
            "tool": held["call"]["name"],
        }
    )
    # A yes without a grant from the gateway is not a yes.
    approved = bool(isinstance(answer, dict) and answer.get("approved") and run.grant)
    await note(
        run,
        "approval.decided",
        target=held["call"]["name"],
        outcome="approved" if approved else "declined",
    )
    tool = tools[held["call"]["name"]]
    if approved or held.get("continuation"):
        # Another agent is waiting too: it is told either way, so it can close its task.
        grant = APPROVED_GRANT.set(run.grant if approved else None)
        try:
            result = await execute(
                run,
                tool,
                held["call"]["args"],
                held.get("continuation"),
                {"approved": approved},
            )
        finally:
            APPROVED_GRANT.reset(grant)
    else:
        result = ToolResult(
            '{"status": "declined", "note": "The customer said no. Nothing was done."}'
        )
    return {"messages": [await as_message(run, held["call"], result)], "held": None}
```

### How orders-tools decides whether a grant fits

The grant must come from the gateway and name this customer, this task, this exact refund and this amount. The proposal ID is unique in the refunds table, so one grant pays out once.

`services/orders_tools/app.py`

```
def check_grant(grant: str, task: TaskContext, pid: str, amount: int) -> str | None:
    """None if the grant fits this exact refund, else why not (for the audit log)."""
    try:
        claims = identity.verify(
            grant, typ="grant+jwt", audience="orders-tools", issuers={"gateway"}
        )
    except TokenError as exc:
        return f"bad grant: {exc}"
    if (claims["sub"], claims["task"]) != (task.user, task.task):
        return "grant is for another person or task"
    if claims.get("pid") != pid or claims.get("amount_cents") != amount:
        return "grant is for another refund"
    return None
```

### How every service checks a token

The key is chosen from our own list of public keys, by the claimed signer, and only if that signer may call here. A token can never bring its own key or pick its own algorithm.

`common/identity.py`

```
def verify(self, token: str, *, typ: str, audience: str, issuers: set[str]) -> dict:
    """Checks the signature, the type, who signed it, who it is for, and the time.

    The key is chosen by the claimed issuer, and only from our own bundle. A token can
    never bring its own key, nor pick its own algorithm.
    """
    try:
        header = jwt.get_unverified_header(token)
        issuer = header.get("kid")
        if issuer not in issuers or issuer not in self.public_keys:
            raise jwt.InvalidIssuerError("not a trusted signer here")
        found = jwt.decode_complete(
            token,
            self.public_keys[issuer],
            algorithms=["EdDSA"],
            audience=audience,
            issuer=issuer,
            leeway=LEEWAY,
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
    except (jwt.PyJWTError, ValueError) as exc:
        raise TokenError(str(exc)) from exc
    if found["header"].get("typ") != typ:
        raise TokenError(f"expected a {typ}")
    return found["payload"]
```

## Run it on your computer

You need Docker and Python 3, but no API key: a stand-in model plays the three agents.

`in the project folder`

```
python scripts/make_env.py
docker compose up --build -d --wait
docker compose run --rm tools python scripts/demo.py
```

For Claude, run `python scripts/make_env.py anthropic` and put your key in `.env`. The tests run with `docker compose run --rm tools pytest`.

## Still to do before real customers use it

- ### Measure a real model

  Claude is fooled far less often than the stand-in. None of the defences relies on that, but answer quality does.
- ### Encrypt the inside

  Tokens prove who is calling; they do not hide the traffic. A service mesh with mTLS adds that.
- ### Keep less, for less long

  A2A tasks expire after two days. Agent memory and conversations need a retention job.
- ### Other languages

  The tool-result rules are written for English. Add the small-model judge for tool results before going wider.

Ordinary texts: [Stanford Alpaca](https://github.com/tatsu-lab/stanford_alpaca). Protocols: [A2A 1.0](https://a2a-protocol.org/latest/specification/), [MCP](https://modelcontextprotocol.io). Agent loop: LangGraph 1.3.
