"""Do the security tests really test something? Break one defence at a time, and check
that at least one test notices.

Each mutation removes a single check from a copy of the code, then runs the tests that
should catch it. A mutation that no test catches ("survived") is a defence that the tests
do not protect, so a later change could remove it unnoticed.

    TEST_POSTGRES_URL=... TEST_REDIS_URL=... python scripts/mutation_check.py [part of a name]
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (what is broken, file, text to replace, replacement, tests that should fail)
MUTATIONS = [
    (
        "tokens of one kind pass as another",
        "common/identity.py",
        'if found["header"].get("typ") != typ:',
        "if False:",
        "tests/test_identity.py",
    ),
    (
        "call and task token may disagree",
        "common/identity.py",
        "if (caller.user, caller.task) != (task.user, task.task):",
        "if False:",
        "tests/test_identity.py",
    ),
    (
        "task tokens accepted from any service",
        "common/identity.py",
        'issuers={"gateway"})',
        "issuers=set(identity.public_keys))",
        "tests/test_identity.py",
    ),
    (
        "tool results are not screened",
        "agents/graph.py",
        'if action == "withhold":',
        "if False:",
        "tests/test_graph.py tests/test_attacks.py -k planted",
    ),
    (
        "a yes without a grant counts",
        "agents/graph.py",
        'answer.get("approved") and run.grant)',
        'answer.get("approved"))',
        "tests/test_graph.py",
    ),
    (
        "no step limit",
        "agents/graph.py",
        'if state.get("steps", 0) >= spec.max_steps:',
        "if False:",
        "tests/test_graph.py",
    ),
    (
        "unknown arguments reach tools",
        "agents/graph.py",
        'if problem := check_arguments(tool, call["args"]):',
        "if False:",
        "tests/test_graph.py",
    ),
    (
        "replaced questions stay in view",
        "agents/graph.py",
        "    while pairs and not isinstance(pairs[0], HumanMessage):",
        "    pairs = earlier\n    while pairs and not isinstance(pairs[0], HumanMessage):",
        "tests/test_graph.py",
    ),
    (
        "planted memory is accepted",
        "agents/memory.py",
        'if not data[0].endswith("+aes"):',
        "if False:",
        "tests/test_graph.py",
    ),
    (
        "refunds without approval",
        "services/orders_tools/app.py",
        "if not grant:\n            return await propose(",
        "if False:\n            return await propose(",
        "tests/test_support.py -k yes",
    ),
    (
        "any grant is accepted",
        "services/orders_tools/app.py",
        "if problem := check_grant(grant, task, pid, amount):",
        "if False:",
        "tests/test_attacks.py -k grant",
    ),
    (
        "refund rules not enforced",
        "services/orders_tools/app.py",
        "if refusal := check_rules(order, order_id, recent):",
        "if (refusal := check_rules(order, order_id, recent)) and order is None:",
        "tests/test_support.py -k rules",
    ),
    (
        "any agent may use orders-tools",
        "services/orders_tools/app.py",
        '{"orders-agent"}))',
        '{"orders-agent", "help-agent"}))',
        "tests/test_attacks.py -k own_agent",
    ),
    (
        "gateway approves anyone's proposal",
        "services/gateway/app.py",
        'if (proposal["sub"], proposal["task"]) != (who.id, str(task_id)):',
        "if False:",
        "tests/test_attacks.py -k someone_elses",
    ),
    (
        "agents take calls from anyone in the bundle",
        "services/specialist/app.py",
        '        {"orchestrator"},\n        open_paths',
        "        set(identity.public_keys),\n        open_paths",
        "tests/test_attacks.py -k orchestrator_with",
    ),
    (
        "an agent may spend as another",
        "services/llm_gateway/app.py",
        "if AGENTS[caller.service] != body.agent:",
        "if False:",
        "tests/test_attacks.py -k spend",
    ),
    (
        "no budget per task",
        "services/llm_gateway/budget.py",
        "limits += [self.per_person[task.tier], self.per_task]",
        "limits += [self.per_person[task.tier], 10**12]",
        "tests/test_attacks.py -k budget",
    ),
    (
        "guardrails fail open",
        "agents/runtime.py",
        'return "withhold", ""',
        'return "allow", text',
        "tests/test_graph.py",
    ),
]


def run(mutation) -> bool:
    """True if some test failed, so the mutation was caught."""
    name, file, old, new, tests = mutation
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "project"
        shutil.copytree(
            ROOT, copy, ignore=shutil.ignore_patterns(".venv", "__pycache__", ".git", "docs")
        )
        target = copy / file
        text = target.read_text()
        if text.count(old) != 1:
            raise SystemExit(f"{name}: the text to replace is not in {file} exactly once")
        target.write_text(text.replace(old, new))
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests.split()],
            cwd=copy,
            capture_output=True,
            text=True,
            timeout=900,
        )
        return result.returncode != 0


def main() -> None:
    survived = []
    chosen = [m for m in MUTATIONS if len(sys.argv) < 2 or sys.argv[1] in m[0]]
    for mutation in chosen:
        caught = run(mutation)
        print(f"{'caught  ' if caught else 'SURVIVED'}  {mutation[0]}", flush=True)
        if not caught:
            survived.append(mutation[0])
    print(
        f"\n{len(chosen) - len(survived)} of {len(chosen)} broken defences were caught by a test."
    )
    sys.exit(1 if survived else 0)


if __name__ == "__main__":
    main()
