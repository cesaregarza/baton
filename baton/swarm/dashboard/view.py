"""Server-render the same compact snapshot a local client can read as JSON."""

from collections import Counter
from datetime import UTC, datetime
from html import escape
from typing import Any

from baton.swarm.dashboard import Report

_LABELS = {
    "completed": "Completed",
    "failed": "Failed",
    "timed_out": "Timed out",
    "interrupted": "Interrupted",
    "refused": "Refused",
    "not_started": "Not started",
    "may_have_started": "Uncertain start",
    "admitted": "Admitted",
    "untouched": "Untouched",
}
_MARKS = {"completed": "✓", "failed": "×", "timed_out": "!", "may_have_started": "?"}


def _e(value: Any) -> str:
    return escape(str(value)) if value is not None else "—"


def _state(seat: Report) -> str:
    # A lost start/outcome record remains uncertain even when other lines contradict it.
    if seat["state"] == "may_have_started":
        return "may_have_started"
    return seat["outcome"] or seat["state"]


def _tile(seat: Report) -> str:
    number, state = seat["seat"], _state(seat)
    label = f"Seat {number} · {_LABELS[state]}"
    return (
        f'<a class="{state}" href="#seat-{number}" aria-label="{label}" title="{label}">'
        f'{number:02} <span aria-hidden="true">{_MARKS.get(state, "·")}</span></a>'
    )


def _launch(record: Report) -> str:
    run, seats = record["run"], record["seats"]
    counts = Counter(_state(seat) for seat in seats)
    legend = "".join(
        f'<li class="{state}"><b>{counts[state]}</b> {label.lower()}</li>'
        for state, label in _LABELS.items()
        if counts[state]
    )
    warning = ""
    if run["damaged_records"]:
        warning = f'<p class="warning">Damaged entries ({run["damaged_records"]}). Verify the original records.</p>'
    return (
        '<section class="launch"><div class="heading"><h2>Launch progress</h2>'
        f'<span class="tag">{_e(run["state"])}</span></div>'
        f'<p class="meta">{_e(run["workspace"])} &nbsp;/&nbsp; {_e(run["id"])} &nbsp;·&nbsp; {len(seats)} seats</p>'
        f'{warning}<nav aria-label="Seats">{"".join(map(_tile, seats))}</nav>'
        f'<ul class="legend">{legend}</ul></section>'
    )


def _concern(seat: Report) -> str:
    state = _state(seat)
    reasons = {
        "may_have_started": "No reliable outcome. Check before retrying.",
        "timed_out": "The turn exceeded its time limit.",
        "interrupted": "The turn stopped early.",
        "not_started": "No client started.",
    }
    reason = reasons.get(state, "")
    if code := seat.get("reason"):
        reason = (
            "The client exited with an error." if code == "client_exit_status" else code.replace("_", " ").capitalize()
        )
    if seat["unknown_sends"]:
        reason += f" Unconfirmed sends ({seat['unknown_sends']})."
    if seat["send_log"] in ("incomplete", "missing") and state != "may_have_started":
        reason += f" Send log {seat['send_log']}."
    if not reason:
        return ""
    number = seat["seat"]
    label = _LABELS[state] if state != "completed" else "Check sends"
    arm = f" · Arm {_e(seat['arm'])}" if seat.get("arm") in ("A", "B") else ""
    return (
        f'<li><a href="#seat-{number}"><b class="number {state}">{number:02}</b>'
        f"<span><strong>{label}</strong>{arm}<small>{_e(reason.strip())}</small></span></a></li>"
    )


def _issues(record: Report) -> str:
    items = "".join(map(_concern, record["seats"]))
    body = f'<ul class="issues">{items}</ul>' if items else "<p>No recorded issues.</p>"
    return f"<section><h2>Seats to check</h2>{body}</section>"


def _seats(record: Report) -> str:
    rows = "".join(
        f'<tr id="seat-{seat["seat"]}"><th scope="row">{seat["seat"]:02}</th>'
        f"<td>{_e(seat.get('arm'))}</td><td>{_e(seat['state'])}</td><td>{_e(seat['outcome'])}</td>"
        f"<td>{_e(seat.get('reason'))}</td><td>{_e(seat['send_log'])}</td><td>{seat['unknown_sends']}</td></tr>"
        for seat in record["seats"]
    )
    totals = " &nbsp;·&nbsp; ".join(
        f"Arm {_e(key)} completed {arm['completed']} of {arm['planned']}"
        for key, arm in (record["arm_counts"] or {}).items()
    )
    by_arm = f"<p>{totals}</p>" if totals else ""
    return (
        f"<details><summary>All seats ({len(record['seats'])})</summary>{by_arm}"
        "<p>Counts cover recorded sends only. An incomplete log can hide additional sends.</p>"
        '<div class="scroll" tabindex="0"><table aria-label="Launch seats"><thead><tr><th>Seat</th><th>Arm</th>'
        "<th>State</th><th>Outcome</th><th>Reason</th><th>Send log</th><th>Unknown sends</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div></details>"
    )


def _scores(trial: Report) -> str:
    arms = trial["arms"]
    baseline = trial["normalization_only"]
    extra = "<th>Normalize only</th>" if baseline else ""
    rows = ""
    note = ""
    if trial["mode"] == "split" or trial["incomplete"] or not trial["scored"]:
        cells = "".join(f"<td>{arm['completed']}/{arm['assigned']}</td>" for arm in arms.values())
        rows += f'<tr><th scope="row">Completed</th>{cells}' + ("<td>—</td>" if baseline else "") + "</tr>"
        if baseline:
            # Normalization runs once per input, even for split or incomplete trials.
            total = sum(arm["assigned"] for arm in arms.values()) if trial["mode"] == "split" else arms["A"]["assigned"]
            note = f"<p>Worker scores cover completed turns. Normalization covers all {total} inputs.</p>"
    if trial["scored"]:
        for field in ("correct", "false_approval", "miss", "wrong", "unknown", "no_evidence"):
            if field in ("miss", "wrong", "unknown") and not any(arm[field] for arm in arms.values()):
                continue
            label = {"false_approval": "False approvals", "miss": "Misses"}.get(
                field, field.replace("_", " ").capitalize()
            )
            cells = "".join(f"<td>{arm[field]}</td>" for arm in arms.values())
            if baseline:
                cells += f"<td>{_e(baseline.get(field))}</td>"
            rows += f'<tr class="{field}"><th scope="row">{label}</th>{cells}</tr>'
    return (
        '<div class="scroll"><table aria-label="Quality by worker"><thead><tr><th>Measure</th>'
        f"<th>Arm A</th><th>Arm B</th>{extra}</tr></thead><tbody>{rows}</tbody></table></div>{note}"
    )


def _counts(trial: Report) -> str:
    metrics = (
        "assigned",
        "completed",
        "attempts",
        "retries",
        "errors",
        "timeouts",
        "uncertain",
        "missing",
        "cost_micros",
    )
    rows = ""
    for key in metrics:
        label = "Cost (micros)" if key == "cost_micros" else key.capitalize()
        values = "".join(f"<td>{_e(arm[key])}</td>" for arm in trial["arms"].values())
        rows += f'<tr><th scope="row">{label}</th>{values}</tr>'
    return (
        "<details><summary>Comparison attempts and costs</summary>"
        "<p>Errors, timeouts and costs include retries. Scripted costs are simulated. "
        "A dash means the cost is unknown.</p>"
        '<div class="scroll"><table aria-label="Comparison attempts"><thead><tr><th>Measure</th>'
        f"<th>Arm A</th><th>Arm B</th></tr></thead><tbody>{rows}</tbody></table></div></details>"
    )


def _trial(trial: Report, demo: bool) -> str:
    pairs = trial["complete_pairs"]
    mode = "Split sample" if pairs is None else f"{pairs} complete pair{'s' if pairs != 1 else ''}"
    caption = "A checks the first word. B checks the whole label."
    if not demo:
        caption = f"Run {_e(trial['run_id'][:8])} · {_e(trial['attribution'].replace('_', ' '))}"
    if not trial["scored"]:
        caption += " · Unscored"
    warning = ""
    if trial["halt_reason"]:
        warning = f'<p class="warning">Stopped · {_e(trial["halt_reason"])}</p>'
    faults = [
        f"{n} {field}"
        for field in ("errors", "timeouts", "uncertain")
        if (n := sum(arm[field] for arm in trial["arms"].values()))
    ]
    if faults:
        warning += f'<p class="warning">Attempts · {" · ".join(faults)}</p>'
    issues = ""
    for key, label in (("disagreements", "Disagreements"), ("incomplete", "Incomplete cases")):
        ids = trial[key]
        if ids:
            shown = ", ".join(map(_e, ids[:8])) + ("…" if len(ids) > 8 else "")
            issues += f"<p><strong>{label} ({len(ids)})</strong> · {shown}</p>"
    return (
        f'<section class="trial"><div class="heading"><h2>A/B comparison</h2><span class="tag">{mode}</span></div>'
        f'<p class="meta">{caption}</p>{warning}{_scores(trial)}{issues}</section>'
    )


def page(report: Report, *, watch: bool = False) -> str:
    """Opt-in refresh re-reads the same sources. Links and tables work without scripts."""
    record, trial = report["record"], report["comparison"]
    refresh = ""
    if report["demo"]:
        action = '<span class="tag">Offline demo</span>'
    elif watch:
        refresh = '<meta http-equiv="refresh" content="10">'
        action = '<a href="./">Pause refresh</a>'
    else:
        action = '<a href="watch">Refresh every 10s</a>'
    if not report["demo"]:
        now = datetime.now(UTC)
        action = f'<time datetime="{now.isoformat()}">Read {now:%H:%M:%S} UTC</time>{action}'
    launch = _launch(record) if record else ""
    issues = _issues(record) if record else ""
    study = _trial(trial, report["demo"]) if trial else ""
    details = (_seats(record) if record else "") + (_counts(trial) if trial else "")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'{refresh}<title>Swarm dashboard · Baton</title><link rel="stylesheet" href="style.css">'
        '<link rel="alternate" type="application/json" href="report.json"></head><body>'
        '<header><strong class="brand">Baton</strong><h1>Swarm dashboard</h1>'
        f'<div class="actions">{action}<a class="json" href="report.json">View JSON</a></div></header>'
        f'<main>{launch}<div class="panels">{issues}{study}</div>{details}</main>'
        "<footer>Read-only snapshot. A recorded turn does not establish correctness or permission to retry.</footer>"
        "</body></html>"
    )
