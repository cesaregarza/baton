"""Synthetic two-worker scenarios for the default-off assignment peer question switch."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from conftest import make_config
from test_aliases import dispatch, rpc
from test_worker_assignments import call, provision_arguments, revoke, worker_call, worker_post, worker_rpc

from baton import assignment_peers, assignments, auth
from baton.config import Assignments
from baton.database.store import connect
from baton.errors import BatonError

ACTION = "peer_question"
UNPAIRED = {"error": "forbidden", "detail": "This assignment has no active paired peer."}
ALPHA_QUESTION = "What is the beta fixture count?"
BETA_QUESTION = "What is the alpha fixture count?"
PEER_TOOLS = {"ask_assignment_peer", "answer_assignment_peer"}
LEGACY_TOOLS = {"read_my_assignment", "checkpoint_assignment"}


def peer_host(tmp_path, *, peer_questions=True):
    flag = str(peer_questions).lower()
    return make_config(
        tmp_path,
        extra=f'[assignments]\nenabled = true\npeer_questions = {flag}\nissuer_roles = ["planner"]\n',
    )


def peer_arguments(member_id, contact, *, goal_id="goal-peers", allowed_actions=("checkpoint", ACTION), digest=None):
    return provision_arguments(
        goal_id=goal_id,
        member_id=member_id,
        assignment_id=f"assignment-{member_id}",
        allowed_actions=list(allowed_actions),
        contact=contact,
        request_id=f"provision-{member_id}",
        membership_token_digest=digest or auth.new_worker_token()[1],
    )


async def provision_peer(client, host, member_id, contact, **options):
    proof, digest = auth.new_worker_token()
    arguments = peer_arguments(member_id, contact, digest=digest, **options)
    issued = await call(client, host, "provision_assignment", arguments)
    assert issued["member_id"] == member_id, issued
    return proof


async def peer_slots(client, host, proof):
    return (await worker_call(client, host, proof, "read_my_assignment"))["peer_questions"]


def test_paired_workers_trade_missing_facts_that_survive_restart(tmp_path):
    host = peer_host(tmp_path)
    bearers = {}

    async def exchange(client):
        # Alpha is issued before its peer exists, so pairing is resolved when a worker writes.
        bearers["alpha"] = await provision_peer(client, host, "member-alpha", "member-beta")
        early = await worker_call(client, host, bearers["alpha"], "ask_assignment_peer", {"question": ALPHA_QUESTION})
        assert early == UNPAIRED
        bearers["beta"] = await provision_peer(client, host, "member-beta", "member-alpha")
        listed = await worker_rpc(client, host, bearers["alpha"], "tools/list", {})
        assert {tool["name"] for tool in listed["result"]["tools"]} == LEGACY_TOOLS | PEER_TOOLS
        assert await worker_call(client, host, bearers["alpha"], "whoami") == {
            "error": "forbidden",
            "detail": "worker credentials may only call read_my_assignment, checkpoint_assignment,"
            " ask_assignment_peer or answer_assignment_peer",
        }
        assert await peer_slots(client, host, bearers["beta"]) == {"outgoing": None, "incoming": None}

        asked = await worker_call(
            client,
            host,
            bearers["alpha"],
            "ask_assignment_peer",
            {"question": ALPHA_QUESTION, "request_id": "alpha-ask"},
        )
        assert set(asked) == {"peer_questions", "replayed"} and asked["replayed"] is False
        outgoing = asked["peer_questions"]["outgoing"]
        assert (outgoing["question"], outgoing["answer"], asked["peer_questions"]["incoming"]) == (
            ALPHA_QUESTION,
            None,
            None,
        )
        await worker_call(
            client, host, bearers["beta"], "ask_assignment_peer", {"question": BETA_QUESTION, "request_id": "beta-ask"}
        )
        assert (await peer_slots(client, host, bearers["beta"]))["incoming"]["question"] == ALPHA_QUESTION
        answered = await worker_call(
            client,
            host,
            bearers["beta"],
            "answer_assignment_peer",
            {"answer": "The beta fixture count is 5.", "request_id": "beta-answer"},
        )
        assert answered["peer_questions"]["incoming"]["answer"] == "The beta fixture count is 5."
        await worker_call(
            client,
            host,
            bearers["alpha"],
            "answer_assignment_peer",
            {"answer": "The alpha fixture count is 3.", "request_id": "alpha-answer"},
        )

    async def after_restart(client):
        alpha = await peer_slots(client, host, bearers["alpha"])
        beta = await peer_slots(client, host, bearers["beta"])
        assert (alpha["outgoing"]["question"], alpha["outgoing"]["answer"]) == (
            ALPHA_QUESTION,
            "The beta fixture count is 5.",
        )
        assert (alpha["incoming"]["question"], alpha["incoming"]["answer"]) == (
            BETA_QUESTION,
            "The alpha fixture count is 3.",
        )
        assert (beta["outgoing"], beta["incoming"]) == (alpha["incoming"], alpha["outgoing"])

    dispatch(host, exchange)
    dispatch(host, after_restart)  # a fresh app on the same database, as a restart is
    text = host.config.audit_path.read_text()
    assert "fixture count" not in text
    peer_lines = [json.loads(line) for line in text.splitlines() if "_assignment_peer" in line]
    assert [(line["tool"], line["role"], line["outcome"], line.get("request_id")) for line in peer_lines] == [
        ("ask_assignment_peer", "worker:member-alpha", "forbidden", None),
        ("ask_assignment_peer", "worker:member-alpha", "ok", "alpha-ask"),
        ("ask_assignment_peer", "worker:member-beta", "ok", "beta-ask"),
        ("answer_assignment_peer", "worker:member-beta", "ok", "beta-answer"),
        ("answer_assignment_peer", "worker:member-alpha", "ok", "alpha-answer"),
    ]


def test_written_slots_are_never_replaced_and_only_exact_retries_replay(tmp_path):
    host = peer_host(tmp_path)

    async def scenario(client):
        alpha = await provision_peer(client, host, "member-alpha", "member-beta")
        beta = await provision_peer(client, host, "member-beta", "member-alpha")
        unasked = await worker_call(client, host, beta, "answer_assignment_peer", {"answer": "Nothing was asked."})
        assert unasked == {"error": "invalid_request", "detail": "Your peer has not asked a question yet."}
        for bad in ("", " padded", "x" * 2001):
            refused = await worker_call(client, host, alpha, "ask_assignment_peer", {"question": bad})
            assert refused["error"] == "invalid_request", bad
        ask = {"question": ALPHA_QUESTION, "request_id": "alpha-ask"}
        first = await worker_call(client, host, alpha, "ask_assignment_peer", ask)
        assert await worker_call(client, host, alpha, "ask_assignment_peer", ask) == {**first, "replayed": True}
        for arguments in (
            {"question": "A replacement question.", "request_id": "alpha-ask"},
            {"question": "A second question.", "request_id": "alpha-ask-2"},
            {"question": ALPHA_QUESTION},
        ):
            refused = await worker_call(client, host, alpha, "ask_assignment_peer", arguments)
            assert refused["error"] == "idempotency_conflict", arguments
        answer = {"answer": "The beta fixture count is 5.", "request_id": "beta-answer"}
        answered = await worker_call(client, host, beta, "answer_assignment_peer", answer)
        assert await worker_call(client, host, beta, "answer_assignment_peer", answer) == {**answered, "replayed": True}
        for arguments in (
            {"answer": "The beta fixture count is 6.", "request_id": "beta-answer"},
            {"answer": "The beta fixture count is 6.", "request_id": "beta-answer-2"},
        ):
            refused = await worker_call(client, host, beta, "answer_assignment_peer", arguments)
            assert refused["error"] == "idempotency_conflict", arguments
        outgoing = (await peer_slots(client, host, alpha))["outgoing"]
        assert outgoing == answered["peer_questions"]["incoming"]
        assert (outgoing["question"], outgoing["answer"]) == (ALPHA_QUESTION, "The beta fixture count is 5.")

    dispatch(host, scenario)


def test_concurrent_requests_store_one_question_and_one_answer(tmp_path):
    config = peer_host(tmp_path).config
    digests = {member: auth.new_worker_token()[1] for member in ("member-alpha", "member-beta")}
    conn = connect(config.db_path)
    try:
        for member, contact in (("member-alpha", "member-beta"), ("member-beta", "member-alpha")):
            assignments.provision(conn, config, "planner", **peer_arguments(member, contact, digest=digests[member]))
        assignment_peers.ensure_schema(conn)
    finally:
        conn.close()
    barrier = threading.Barrier(2)

    def write(operation, member, field, text, request_id):
        own = connect(config.db_path)
        try:
            barrier.wait()
            options = {field: text, "request_id": request_id, "expected_member_id": member}
            return operation(own, config, digests[member], **options)
        except BatonError as error:
            return error.code
        finally:
            own.close()

    with ThreadPoolExecutor(2) as pool:
        same = [
            pool.submit(write, assignment_peers.ask, "member-alpha", "question", ALPHA_QUESTION, "alpha-ask")
            for _ in range(2)
        ]
        retried = [future.result() for future in same]
        competing = [
            pool.submit(write, assignment_peers.answer, "member-beta", "answer", text, request_id)
            for text, request_id in (("The beta count is 5.", "beta-5"), ("The beta count is 6.", "beta-6"))
        ]
        answered = [future.result() for future in competing]
    assert sorted(result["replayed"] for result in retried) == [False, True]
    assert retried[0]["peer_questions"] == retried[1]["peer_questions"]
    [winner] = [result for result in answered if isinstance(result, dict)]
    assert [result for result in answered if not isinstance(result, dict)] == ["idempotency_conflict"]
    conn = connect(config.db_path)
    try:
        stored = conn.execute(
            "SELECT q.question, a.answer FROM worker_peer_questions q JOIN worker_peer_answers a"
            " ON a.assignment_id = q.assignment_id"
        ).fetchall()
        assert [(row["question"], row["answer"]) for row in stored] == [
            (ALPHA_QUESTION, winner["peer_questions"]["incoming"]["answer"])
        ]
    finally:
        conn.close()


def test_only_reciprocal_granted_members_of_one_goal_are_paired(tmp_path):
    host = peer_host(tmp_path)

    async def scenario(client):
        itself = await call(
            client, host, "provision_assignment", peer_arguments("member-self", "member-self", allowed_actions=[ACTION])
        )
        assert itself == {
            "error": "invalid_request",
            "detail": "peer_question requires contact to name the paired member, not this member",
        }
        alpha = await provision_peer(client, host, "member-alpha", "member-beta")
        beta = await provision_peer(client, host, "member-beta", "member-alpha")
        # A third granted member that names alpha is not named back.
        third = await provision_peer(client, host, "member-third", "member-alpha")
        # Reciprocal contacts are display text unless both assignments carry the grant.
        display = await provision_peer(client, host, "member-display", "member-granted", allowed_actions=["checkpoint"])
        granted = await provision_peer(client, host, "member-granted", "member-display")
        # Reciprocal grants in different goals do not pair.
        elsewhere = await provision_peer(client, host, "member-elsewhere", "member-home", goal_id="goal-other")
        home = await provision_peer(client, host, "member-home", "member-elsewhere")
        for proof in (third, granted, elsewhere, home):
            refused = await worker_call(client, host, proof, "ask_assignment_peer", {"question": "Who hears this?"})
            assert refused == UNPAIRED
        for name, arguments in (
            ("ask_assignment_peer", {"question": "Who hears this?"}),
            ("answer_assignment_peer", {"answer": "Nobody."}),
        ):
            assert await worker_call(client, host, display, name, arguments) == {
                "error": "forbidden",
                "detail": "this assignment does not allow peer questions",
            }
        assert "peer_questions" not in await worker_call(client, host, display, "read_my_assignment")
        for proof in (alpha, beta):
            assert await peer_slots(client, host, proof) == {"outgoing": None, "incoming": None}
        conn = connect(host.config.db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM worker_peer_questions").one()[0] == 0
        finally:
            conn.close()

    dispatch(host, scenario)


def test_switches_hide_peer_state_and_revocation_stops_writes(tmp_path):
    host = peer_host(tmp_path, peer_questions=False)
    state = {}
    checkpoint = {"checkpoint": "peer toggle checkpoint", "expected_checkpoint_revision": 0, "request_id": "toggle"}

    def restart_with(**switches):
        host.config = replace(host.config, assignments=Assignments(issuer_roles=("planner",), **switches))

    def stored_state():
        conn = connect(host.config.db_path)
        try:
            version = conn.execute("SELECT version FROM schema_version").one()[0]
            return conn.table_exists("worker_peer_questions"), version
        finally:
            conn.close()

    async def planner_tools(client):
        listed = await rpc(client, host, "tools/list", {}, role="planner")
        return {tool["name"] for tool in listed["result"]["tools"]}

    async def off_by_default(client):
        refused = await call(client, host, "provision_assignment", peer_arguments("member-alpha", "member-beta"))
        assert refused == {
            "error": "invalid_request",
            "detail": "peer_question requires assignments.peer_questions to be enabled",
        }
        assert not await planner_tools(client) & PEER_TOOLS
        exists, state["version"] = stored_state()
        assert not exists

    async def pair_ask_and_checkpoint(client):
        assert stored_state() == (True, state["version"])
        state["alpha"] = await provision_peer(client, host, "member-alpha", "member-beta")
        state["beta"] = await provision_peer(client, host, "member-beta", "member-alpha")
        await worker_call(
            client,
            host,
            state["alpha"],
            "ask_assignment_peer",
            {"question": ALPHA_QUESTION, "request_id": "alpha-ask"},
        )
        receipt = await worker_call(client, host, state["alpha"], "checkpoint_assignment", checkpoint)
        assert receipt["allowed_actions"] == ["checkpoint", ACTION]

    async def peer_switch_off(client):
        assert not await planner_tools(client) & PEER_TOOLS
        listed = await worker_rpc(client, host, state["alpha"], "tools/list", {})
        assert {tool["name"] for tool in listed["result"]["tools"]} == LEGACY_TOOLS
        view = await worker_call(client, host, state["alpha"], "read_my_assignment")
        assert view["allowed_actions"] == ["checkpoint"] and "peer_questions" not in view
        replay = await worker_call(client, host, state["alpha"], "checkpoint_assignment", checkpoint)
        assert (replay["replayed"], replay["allowed_actions"]) == (True, ["checkpoint"])
        direct = await worker_rpc(
            client,
            host,
            state["alpha"],
            "tools/call",
            {"name": "ask_assignment_peer", "arguments": {"question": ALPHA_QUESTION}},
        )
        guidance = "worker credentials may only call read_my_assignment or checkpoint_assignment"
        assert direct["error"]["message"] == guidance

    async def assignments_off(client):
        assert not await planner_tools(client) & PEER_TOOLS
        response = await worker_post(client, host, state["alpha"], "tools/call", {"name": "read_my_assignment"})
        assert response.status_code == 401

    async def restored_then_revoked(client):
        view = await worker_call(client, host, state["alpha"], "read_my_assignment")
        assert view["allowed_actions"] == ["checkpoint", ACTION]
        assert view["peer_questions"]["outgoing"]["question"] == ALPHA_QUESTION
        replay = await worker_call(client, host, state["alpha"], "checkpoint_assignment", checkpoint)
        assert replay["allowed_actions"] == ["checkpoint", ACTION]
        assert (await peer_slots(client, host, state["beta"]))["incoming"]["question"] == ALPHA_QUESTION
        assert (await revoke(client, host, "member-beta"))["active"] is False
        response = await worker_post(client, host, state["beta"], "tools/call", {"name": "read_my_assignment"})
        assert response.status_code == 401
        # The pair has ended, so even an exact retry and an answer to nothing new are refused.
        for name, arguments in (
            ("ask_assignment_peer", {"question": ALPHA_QUESTION, "request_id": "alpha-ask"}),
            ("answer_assignment_peer", {"answer": "Too late."}),
        ):
            assert await worker_call(client, host, state["alpha"], name, arguments) == UNPAIRED
        kept = (await peer_slots(client, host, state["alpha"]))["outgoing"]
        assert (kept["question"], kept["answer"]) == (ALPHA_QUESTION, None)

    dispatch(host, off_by_default)
    restart_with(enabled=True, peer_questions=True)
    dispatch(host, pair_ask_and_checkpoint)
    restart_with(enabled=True, peer_questions=False)
    dispatch(host, peer_switch_off)
    restart_with(enabled=False, peer_questions=True)
    dispatch(host, assignments_off)
    restart_with(enabled=True, peer_questions=True)
    dispatch(host, restored_then_revoked)
