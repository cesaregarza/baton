"""Optional evidence that is torn, stale, contradicted or unmeasured stays unknown, and strict records stay strict.

Each scenario builds a synthetic record through the launcher's recorder and a seat's bridge log. No host is
contacted and no client is run, except one short interpreter that `launcher._turn` starts.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

from test_swarm import ASKED, NEW, PLAN, SEEN
from test_swarm_adapter import note_form
from test_swarm_evidence import ordered_run, seat_of

from baton import monotonic
from baton.swarm import evidence, journal, launcher, receipts, startup
from baton.swarm.providers import Turn

CLOCK = "c0" * 32
SECOND = 10**9
OFFERED = [SEEN, ASKED, NEW]  # three targets of one `choice` seat, in their sealed order
WATCHED = [f"obs_{digit * 32}" for digit in "123"]
OTHER_POST = "msg_" + "9a" * 8  # a post the host stored under the seat's alias, whose receipt the record lacks


def run_of(path: Path, targets: list[str], seats: int = 1) -> receipts.Recorder:
    """An `EVIDENCE` record whose `choice` seats are offered `targets` and have all reached their start."""
    work = [{"assignment_id": "pick-1", "assignment_version": 2, "targets": targets, "selection": "choice"}] * seats
    recorder = receipts.create(path, agents=seats, work=work, schema=receipts.EVIDENCE, **PLAN)
    recorder.prepare((CLOCK, 1 * SECOND), (CLOCK, 2 * SECOND))
    own = [receipts.prompt_digest(f"the prompt of seat {number}") for number in range(1, seats + 1)]
    recorder.assign("the prompt", own)
    for number, digest in enumerate(own, 1):
        recorder.admit(number)
        assert recorder.identity(number, f"swarm-0a1b2c3d-{number}", "a41c") and recorder.start(number, digest)
    return recorder


def bridge(recorder: receipts.Recorder, seat: int = 1) -> receipts.SendLog:
    return receipts.SendLog(recorder.seat_file(seat, "synthetic-alias-id")["record"], {})


def finish(recorder: receipts.Recorder, *outcomes: dict) -> None:
    """Close every seat's log and the run. A seat with no outcome given completed."""
    for number in range(1, len(outcomes) + 1):
        recorder.settle(number, False)
        assert recorder.outcome(number, outcomes[number - 1])
    assert recorder.note("finished")
    recorder.close()


def tear(record: Path, fragment: bytes, name: str = "sends-1.jsonl") -> None:
    """Leave `fragment` at the end of a log with no newline, as a writer that died partway would."""
    with open(record / name, "ab") as log:
        log.write(fragment)


def test_a_torn_optional_line_is_unknown_and_a_torn_mandatory_line_still_ends_the_log(tmp_path, monkeypatch):
    form = note_form()
    # An optional append that came up short, then a bridge that died inside another: neither is damage.
    spared = tmp_path / "spared"
    recorder, log = ordered_run(spared, form, schema=receipts.EVIDENCE)
    whole = journal._append

    def short(fd: int, *records: dict, lead: bytes = b"") -> None:
        if not lead:
            return whole(fd, *records)
        line = lead + json.dumps(records[0]).encode()
        os.write(fd, line[: len(line) // 2])
        raise OSError("short write")

    with monkeypatch.context() as patch:
        patch.setattr(monotonic, "now", lambda: (CLOCK, 5 * SECOND))
        patch.setattr(journal, "_append", short)
        assert log.mark("bridge_started") is False
    assert not (spared / "sends-1.jsonl").read_bytes().endswith(b"\n")
    assert log.blocked() and log.saved  # the next mandatory line is saved, and the writer goes on
    tear(spared, receipts.SPARE_LEAD + b'{"at":"20261222T0')
    log.close()
    finish(recorder, {"outcome": "completed"})  # the settlement is clean, or the outcome would not be saved
    saved = receipts.inspect(spared)
    seat = saved["seats"][0]
    assert (saved["run"]["state"], saved["run"]["damaged_records"]) == ("finished", 0)
    assert (seat["send_log"], seat["outcome"], seat["blocked_writes"]) == ("complete", "completed", 1)
    assert all(mark["phase"] != "bridge_started" for mark in seat["evidence"]["marks"])  # what it held is unknown

    # The same bytes without the optional lead are a mandatory line cut short: no later line is saved.
    fatal = tmp_path / "fatal"
    recorder, log = ordered_run(fatal, form, schema=receipts.EVIDENCE)
    tear(fatal, b'{"at":"20261222T0')
    assert not log.blocked() and not log.saved
    recorder.settle(1, False)
    assert not recorder.saved
    assert seat_of(fatal)["send_log"] == "damaged"

    # A record of an earlier schema holds no optional line, so the lead spares nothing there.
    older = tmp_path / "older"
    recorder, log = ordered_run(older, form, schema=receipts.DIAGNOSTICS)
    tear(older, receipts.SPARE_LEAD + b'{"at":"20261222T0')
    assert not log.blocked()
    recorder.close()
    assert seat_of(older)["send_log"] == "damaged"


def test_a_conclusion_is_read_only_under_the_binding_it_was_saved_for(tmp_path):
    record = tmp_path / "run"
    recorder = run_of(record, [SEEN])
    log = bridge(recorder)
    assert log.read_exact({"message_id": SEEN, "seq": 4, "content": "0" * 64})
    assert log.conclude("unchanged", SEEN) == "recorded"
    assert log.conclude("unchanged", SEEN) == "repeated"
    assert log.conclude("unable", SEEN) == "conflict"
    log.close()
    finish(recorder, {"outcome": "completed"})

    def concluded() -> tuple[list[dict], dict]:
        return seat_of(record)["evidence"]["conclusions"], evidence.view(record)["seats"][0]["conclusion"]

    kept, shown = concluded()
    assert kept == [{"conclusion": "unchanged", "message_id": SEEN, "bound": True}]
    assert (shown["state"], shown["code"], shown["message_id"]) == ("recorded", "unchanged", SEEN)

    # The plan and its `bound` line replaced by another sealed revision: the read is still there, the binding is not.
    run_log = record / "run.jsonl"
    original = run_log.read_text()
    lines = [json.loads(line) for line in original.split("\n") if line]
    lines[1]["assignment_version"] = 3
    lines[0]["bindings"] = [receipts.binding_digest(lines[1])]
    run_log.write_text("".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
    kept, shown = concluded()
    assert seat_of(record)["assignment_version"] == 3 and receipts.inspect(record)["run"]["damaged_records"] == 0
    assert kept == [{"conclusion": "unchanged", "message_id": SEEN, "bound": False}]
    assert (shown["state"], shown["code"], shown["message_id"]) == ("unbound", None, None)

    # The `bound` line lost: no binding is proven, so no conclusion is.
    plan, _, *rest = original.split("\n")
    run_log.write_text("\n".join([plan, *rest]))
    kept, shown = concluded()
    assert [one["bound"] for one in kept] == [False] and (shown["state"], shown["code"]) == ("unbound", None)
    assert seat_of(record)["send_log"] == "complete"  # and the strict account of the turn is what it was


def chosen_run(path: Path, looked: int = 2) -> dict:
    """A settled record whose one `choice` seat inspected the first `looked` of `OFFERED`, and its seat as viewed."""
    recorder = run_of(path, OFFERED)
    log = bridge(recorder)
    for observation, post in list(zip(WATCHED, OFFERED, strict=True))[:looked]:
        assert log.inspected({"observation": observation, "message_id": post, "opening": post}, "allowed")
    log.close()
    finish(recorder, {"outcome": "completed"})
    return evidence.view(path)["seats"][0]


def hosted(seat: dict, **changes) -> dict:
    """What a host that kept exactly this seat's own inspections would answer for it, with `changes` to its entry."""
    looked = [{name: one[name] for name in ("observation", "message_id", "opening")} for one in seat["inspections"]]
    entry = {"seat": 1, "identity": evidence.seat_identity(seat)}
    entry |= {"assignment": seat["assignment_id"], "revision": seat["assignment_version"]}
    entry |= {"state": evidence.seat_state(seat), "inspections": looked, "linked": {}, "stored": []} | changes
    found = {"evidence": evidence.HOST, "workspace": "north", "run": "0a1b2c3d", "observations_through": 3}
    found |= {"seats": [entry]}
    return found | {"seal": evidence.host_seal(found)}


def offered(record: Path, host: dict | None, exclusive: bool = False) -> tuple[str, list[dict]]:
    seen = evidence.offers(record, host=host, exclusive=exclusive)
    return seen["host"], seen["reservations"][0]["observations"]


def test_a_host_account_proves_an_absence_only_whole_and_of_the_seat_as_it_reads_now(tmp_path):
    record = tmp_path / "run"
    seat = chosen_run(record, looked=1)
    # An inspection the host kept, whose reply never reached the bridge.
    lost = {"observation": WATCHED[1], "message_id": ASKED, "opening": ASKED}

    word, seen = offered(record, hosted(seat))
    assert word == "joined" and [one["unchosen"] for one in seen] == [False, True, True]
    assert [one["reason"] for one in seen] == ["inspected", "settled_unchosen", "settled_unchosen"]

    # The host-only inspection is kept, from a whole account and from one taken of another state of the seat.
    kept = hosted(seat)["seats"][0]["inspections"]
    for state, used in ((evidence.seat_state(seat), "joined"), ("0" * 64, "partial")):
        word, seen = offered(record, hosted(seat, state=state, inspections=[*kept, lost]))
        assert word == used and (seen[1]["inspected"], seen[1]["inspected_by"]) == (True, ["host"])
        assert seen[2]["unchosen"] is (used == "joined")

    # An account of another state, and one that lacks an inspection the record proves, prove no absence.
    for stale in (hosted(seat, state="0" * 64), hosted(seat, inspections=[])):
        word, seen = offered(record, stale)
        assert word == "partial" and seen[0]["inspected"] is True
        withheld = [(one["inspected"], one["unchosen"], one["reason"]) for one in seen[1:]]
        assert withheld == [(None, False, "host_unread")] * 2
        assert not any(one["uncertain"] for one in seen)

    # One for another revision is no account of this seat, and one the record contradicts unsettles it.
    word, seen = offered(record, hosted(seat, revision=9, inspections=[*kept, lost]))
    assert word == "partial" and [one["inspected"] for one in seen] == [True, None, None]
    moved = {"observation": WATCHED[0], "message_id": NEW, "opening": NEW}
    word, seen = offered(record, hosted(seat, inspections=[moved]))
    assert word == "partial" and {one["reason"] for one in seen} == {"evidence_conflict"}
    assert all(one["uncertain"] and not one["unchosen"] for one in seen) and seen[0]["inspected"] is True

    # Anything that is not the whole sealed answer for this run is not used at all.
    whole = hosted(seat)
    broken = (
        {**whole, "observations_through": 9},
        {name: value for name, value in whole.items() if name != "seal"},
        {**whole, "evidence": "host-evidence/v0"},
        hosted(seat) | {"run": "ffffffff"},
        {**whole, "seats": [{"seat": 1, "inspections": [], "linked": {}}]},
        {**whole, "seats": "none"},
        "host",
    )
    for given in broken:
        word, seen = offered(record, given)
        assert word == "mismatched" and [one["unchosen"] for one in seen] == [False] * 3, given
        assert [one["inspected"] for one in seen] == [True, None, None]
    assert offered(record, None)[0] == "none"


def test_what_a_host_showed_under_one_alias_and_code_is_never_credited_to_another_identity(tmp_path):
    record = tmp_path / "run"
    seat = chosen_run(record, looked=1)
    lost = {"observation": WATCHED[1], "message_id": ASKED, "opening": ASKED}
    kept = hosted(seat)["seats"][0]["inspections"]
    taken = hosted(seat, state="0" * 64, inspections=[*kept, lost], linked={NEW: [OTHER_POST]})
    # A stale account of the same identity still gives its positives.
    word, seen = offered(record, taken)
    assert word == "partial" and [one["inspected"] for one in seen] == [True, True, None]
    assert (seen[2]["confirmed"], seen[1]["inspected_by"]) == (True, ["host"])

    # The same run, seat, assignment and revision under another saved code is another identity: none of it joins.
    run_log = record / "run.jsonl"
    run_log.write_text(run_log.read_text().replace('"code":"a41c"', '"code":"b52d"'))
    now = evidence.view(record)["seats"][0]
    assert (now["code"], now["assignment_version"]) == ("b52d", seat["assignment_version"])
    assert evidence.seat_identity(now) != evidence.seat_identity(seat) and evidence.seat_identity(now) is not None
    assert evidence.seat_identity(now | {"alias": None}) is None
    for given in (taken, hosted(seat, inspections=[*kept, lost], linked={NEW: [OTHER_POST]})):
        word, seen = offered(record, given)
        assert word == "partial" and [one["inspected"] for one in seen] == [True, None, None]
        assert seen[2]["confirmed"] is not True and seen[1]["inspected_by"] == []
        assert not any(one["unchosen"] for one in seen)
    # An entry with no identity is no whole answer at all.
    bare = hosted(now)
    del bare["seats"][0]["identity"]
    assert offered(record, bare | {"seal": evidence.host_seal(bare)})[0] == "mismatched"
    assert offered(record, hosted(now))[0] == "joined"


def test_the_optional_lead_governs_its_whole_line_and_never_makes_a_mandatory_one(tmp_path):
    form = note_form()
    stamp = {"at": "20261222T000000Z", "run": PLAN["run"], "seat": 1}
    mark = stamp | {"event": "mark", "phase": "serving", "clock": CLOCK, "ticks": 5}

    def framed(row: object) -> bytes:
        return receipts.SPARE_LEAD + json.dumps(row, separators=(",", ":")).encode() + b"\n"

    # A framed row with an unsupported event, with none, with another event's name and with no object: unknown.
    spared = tmp_path / "spared"
    recorder, log = ordered_run(spared, form, schema=receipts.EVIDENCE)
    nameless = {name: value for name, value in mark.items() if name != "event"}
    for row in (mark | {"event": "marx"}, nameless, mark | {"event": "closed"}, mark | {"event": ["mark"]}, [1]):
        tear(spared, framed(row))
    tear(spared, framed(mark))  # and a whole optional row is still read
    assert log.blocked() and log.saved
    log.close()
    finish(recorder, {"outcome": "completed"})
    saved = receipts.inspect(spared)
    seat = saved["seats"][0]
    assert (saved["run"]["damaged_records"], seat["send_log"], seat["blocked_writes"]) == (0, "complete", 1)
    assert [one["phase"] for one in seat["evidence"]["marks"]].count("serving") == 1

    # A whole mandatory row under the lead is never that row: it counts for nothing and is damage.
    acting = tmp_path / "acting"
    recorder, log = ordered_run(acting, form, schema=receipts.EVIDENCE)
    tear(acting, framed(stamp | {"event": "blocked"}))
    assert "blocked_writes" not in seat_of(acting) and seat_of(acting)["send_log"] == "damaged"
    assert not log.blocked() and not log.saved
    recorder.close()

    # Without the lead an unsupported row is damage as it always was, and so is a framed one in an earlier schema.
    for name, schema, row in (
        ("bare", receipts.EVIDENCE, json.dumps(mark | {"event": "marx"}).encode() + b"\n"),
        ("older", receipts.DIAGNOSTICS, framed(mark | {"event": "marx"})),
    ):
        recorder, log = ordered_run(tmp_path / name, form, schema=schema)
        tear(tmp_path / name, row)
        assert not log.blocked() and seat_of(tmp_path / name)["send_log"] == "damaged", name
        recorder.close()


def test_the_strict_close_keeps_the_reading_taken_before_any_optional_account(tmp_path, monkeypatch):
    credentials = tmp_path / "seat-1.json"
    credentials.with_suffix("").mkdir()
    order: list[str] = []

    class Ordered(Client):
        def failure(self, returncode: int | None, stdout: bytes) -> str | None:
            order.append("outcome")
            return None

    def step(name: str):
        return lambda *given: order.append(name)

    given = (Ordered([sys.executable, "-c", "pass"]), None, "m", "the prompt", credentials, 60.0)
    optional = (step("account"), lambda: None, step("ran"), step("strict"))
    ended = launcher._turn(*given, threading.Event(), (), *optional)
    assert ended["outcome"] == "completed" and order == ["outcome", "strict", "ran", "account"]
    # A client that never started has no such reading, and its close then takes its own.
    stopped = threading.Event()
    stopped.set()
    order.clear()
    assert launcher._turn(*given, stopped, (), *optional) == {"outcome": "not_started"} and order == []

    # The close keeps the reading it is given, however much later it is called, and an unknown one stays unknown.
    monkeypatch.setattr(monotonic, "now", lambda: (CLOCK, 99 * SECOND))
    receipt = {"observation": WATCHED[0], "message_id": SEEN, "opening": SEEN}
    for name, read, kept in (
        ("given", ((CLOCK, 7 * SECOND),), {"clock": CLOCK, "ticks": 7 * SECOND}),
        ("unknown", (None,), None),
        ("own", (), {"clock": CLOCK, "ticks": 99 * SECOND}),
    ):
        recorder = run_of(tmp_path / name, [SEEN])
        log = bridge(recorder)
        assert log.inspected(receipt, "allowed")
        log.close()
        recorder.settle(1, False, *read)
        assert recorder.outcome(1, {"outcome": "completed"}) and recorder.note("finished")
        recorder.close()
        seat = seat_of(tmp_path / name)
        assert (seat.get("settled"), seat["send_log"]) == (kept, "complete"), name


def test_two_selections_under_an_exclusive_rule_prove_no_target_unchosen(tmp_path):
    record = tmp_path / "run"
    seat = chosen_run(record, looked=2)
    # Without the rule the host's whole account proves the third target unchosen.
    _, seen = offered(record, hosted(seat))
    assert (seen[2]["unchosen"], seen[2]["reason"], seen[2]["uncertain"]) == (True, "settled_unchosen", False)
    # With it, two known selections contradict the rule: the negative is withheld, with or without the host.
    for host in (hosted(seat), None):
        _, seen = offered(record, host, exclusive=True)
        assert [one["reason"] for one in seen] == ["inspected", "inspected", "selection_conflict"]
        assert [one["selected"] for one in seen] == [True, True, None]
        assert all(one["uncertain"] and not one["unchosen"] for one in seen)
    counted = evidence.tally(evidence.offers(record, host=hosted(seat), exclusive=True))["targets"]
    assert [counted[post]["unchosen"] for post in OFFERED] == [0, 0, 0]


def marked(log: receipts.SendLog, monkeypatch, *steps: tuple[str, int]) -> list[bool]:
    """Read each step into a bridge's log at the given second of `CLOCK`."""
    kept = []
    for phase, second in steps:
        monkeypatch.setattr(monotonic, "now", lambda second=second: (CLOCK, second * SECOND))
        kept.append(log.mark(phase))
    return kept


def test_startup_spans_never_join_two_bridges_and_only_a_process_that_ran_is_timed(tmp_path, monkeypatch):
    monkeypatch.setattr(monotonic, "now", lambda: (CLOCK, 5 * SECOND))
    record = tmp_path / "run"
    recorder = run_of(record, [SEEN], seats=3)
    # Seat 1: a bridge that failed after it connected, then one that came to serve.
    failed, served = bridge(recorder), bridge(recorder)
    assert marked(failed, monkeypatch, ("bridge_started", 11), ("host_connected", 12)) == [True, True]
    steps = (("bridge_started", 20), ("host_connected", 21), ("catalog_listed", 23), ("serving", 25))
    assert all(marked(served, monkeypatch, *steps))
    recorder.ran(1, (CLOCK, 10 * SECOND), (CLOCK, 30 * SECOND))
    # Seat 2: one bridge. A process whose own start is not in the log saves no later step.
    only, unstarted = bridge(recorder, 2), bridge(recorder, 2)
    assert all(marked(only, monkeypatch, ("bridge_started", 11), ("host_connected", 12), ("catalog_listed", 14)))
    assert marked(unstarted, monkeypatch, ("serving", 15)) == [False]
    recorder.ran(2, (CLOCK, 10 * SECOND), (CLOCK, 16 * SECOND))
    # Seat 3: its client never started, so the launcher has no reading of a process for it.
    recorder.ran(3, None, None)
    for log in (failed, served, only, unstarted):
        log.close()
    monkeypatch.setattr(monotonic, "now", lambda: (CLOCK, 40 * SECOND))
    unstarted_client = {"outcome": "failed", "reason": "client_not_started"}
    finish(recorder, {"outcome": "completed"}, {"outcome": "completed"}, unstarted_client)

    one, two, three = (seat["startup"] for seat in evidence.view(record)["seats"])
    assert (one["counts"]["bridge_started"], one["counts"]["host_connected"], one["clock"]) == (2, 2, "one")
    between = ("host_connection", "catalog_discovery", "identity_check")
    assert [one["seconds"][name] for name in between] == [None, None, None]
    assert (one["seconds"]["until_bridge"], one["seconds"]["first_usable_tool"]) == (1.0, 15.0)
    assert (one["seconds"]["invocation"], one["seconds"]["provider_preparation"]) == (20.0, 1.0)
    assert (two["seconds"]["host_connection"], two["seconds"]["catalog_discovery"]) == (1.0, 2.0)
    assert (two["seconds"]["first_usable_tool"], two["counts"]["serving"]) == (None, 0)
    assert "client_startup" not in one["seconds"]
    assert (three["counts"]["invoking"], three["counts"]["returned"], three["seconds"]["invocation"]) == (0, 0, None)

    told = startup.summary([record], "fixture results")
    assert told["worker_seconds"] == 26.0 and told["seconds"]["invocation"]["unknown"] == 1

    # A run whose only client never started has no worker time, and that is null, never zero.
    idle = tmp_path / "idle"
    finish(run_of(idle, [SEEN]), {"outcome": "failed", "reason": "client_not_started"})
    assert startup.summary([idle])["worker_seconds"] is None
    # So has a run whose client ran with no reading of it.
    unread = tmp_path / "unread"
    finish(run_of(unread, [SEEN]), {"outcome": "completed"})
    assert startup.summary([unread, record])["worker_seconds"] is None


class Client:
    """A fictional client: one command, and an optional account whose lookup itself fails."""

    def __init__(self, argv: list[str]) -> None:
        self.argv = argv

    def turn(self, prepared: object, model: str, prompt: str, mcp_server: list[str]) -> Turn:
        return Turn(self.argv, dict(os.environ), b"")

    def failure(self, returncode: int | None, stdout: bytes) -> str | None:
        return None

    @property
    def observed(self) -> object:
        raise RuntimeError("no account")

    def timings(self, stdout: bytes) -> dict:
        return {"session": 1.5, "relay": "soon"}


def test_the_launcher_reads_its_clock_around_a_process_that_ran_and_no_optional_account_reaches_the_turn(
    tmp_path, monkeypatch
):
    credentials = tmp_path / "seat-1.json"
    credentials.with_suffix("").mkdir()
    readings = iter(range(1, 100))
    seen: list[tuple] = []

    def ran(*read: int) -> None:
        seen.append(read)

    def turn(argv: list[str], stop: threading.Event, saw=None) -> dict:
        seen.clear()
        given = (Client(argv), None, "m", "the prompt", credentials, 60.0, stop, ())
        return launcher._turn(*given, saw, lambda: next(readings), ran)

    def raises(stdout: bytes) -> None:
        raise RuntimeError("an account that broke")

    ended = turn([sys.executable, "-c", "pass"], threading.Event(), raises)
    assert ended["outcome"] == "completed" and len(seen) == 1 and seen[0][1] == seen[0][0] + 1
    assert turn([str(tmp_path / "no-such-client")], threading.Event()) == {
        "outcome": "failed",
        "reason": "client_not_started",
    }
    assert seen == []
    stopped = threading.Event()
    stopped.set()
    assert turn([sys.executable, "-c", "pass"], stopped) == {"outcome": "not_started"} and seen == []

    # A sibling loses shared authority during the last clock read, after the seat's own check passed.
    halted = threading.Event()
    given = (Client([sys.executable, "-c", "pass"]), None, "m", "prompt", credentials, 60.0, threading.Event(), ())
    assert launcher._turn(*given, clock=halted.set, halted=halted, ready=lambda: True) == {"outcome": "not_started"}

    # A property that raises is dropped like a call that raises, and the other account is still kept.
    monkeypatch.setattr(monotonic, "now", lambda: (CLOCK, 5 * SECOND))
    record = tmp_path / "run"
    recorder = run_of(record, [SEEN])
    launcher._witness(recorder, Client([]), 1, b"")
    finish(recorder, {"outcome": "completed"})
    held = seat_of(record)["evidence"]
    assert (held["spans"], held["observed"]) == ([{"phase": "session", "seconds": 1.5}], [])
    assert seat_of(record)["send_log"] == "complete"
