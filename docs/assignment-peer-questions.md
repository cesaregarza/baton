# Assignment peer questions

Peer questions let two paired assignment workers exchange one short question
and one short answer in each direction. They are an optional extension of the
[worker assignment pilot](worker-assignments.md). They are not messaging.
Nothing is delivered to a mailbox, wake, board, conversation, graph or wiki.
A worker sees a question or an answer the next time it reads its assignment.

## Switch

The switch is `peer_questions` under `[assignments]`. It defaults to `false`
and has no effect unless `enabled = true`. Restart Baton after changing it.

```toml
[assignments]
enabled = true
peer_questions = true
issuer_roles = ["planner"]
```

It is independent of `result_review`. Turning it off removes the two peer
tools, omits the `peer_questions` field, and hides `peer_question` from the
effective `allowed_actions` a worker sees. That includes a replayed checkpoint
receipt. Stored grants, questions and answers are kept. Turning it back on
restores them.

The peer tables `worker_peer_questions` and `worker_peer_answers` are optional.
An enabled startup creates them. A
paired write also creates them inside its own transaction if they are missing.
They never change the existing assignment tables.

## Pairing

An issuer pairs two members by giving both assignments all of the following.

- The same `goal_id`.
- `"peer_question"` in `allowed_actions`.
- A `contact` set to the other member's `member_id`.

Either member can be provisioned first. The second member need not exist yet.
Provisioning refuses `peer_question` while the switch is off. It also refuses
a `contact` that names the member itself.

A contact on its own routes nothing. Without the grant on both assignments
it stays display text. A third member that names one of the pair as its
contact is not paired with it, because the pair does not name it back.

## Asking and answering

`ask_assignment_peer(question, request_id)` asks the paired member. Each
assignment asks once. The peer must be active and paired at the time.

`answer_assignment_peer(answer, request_id)` answers the one question the
paired member asked. Each assignment answers once. No question id is needed
because an assignment receives at most one question.

Neither call names a recipient. Baton derives the pair from the bearer and both
stored assignments. Question and answer text is 1 to 2,000 characters with no
leading or trailing whitespace. `request_id` is optional and at most 128
characters.

`read_my_assignment()` adds `peer_questions` for a granted assignment while the
switch is on. It holds `outgoing` and `incoming`. Each is `null` or carries
`question`, `asked_at`, `answer` and `answered_at`. The answer fields stay
`null` until the peer answers. The slots survive a restart.

## Retries and refusals

Baton checks the bearer, its peer, their goal, both grants and both active
memberships inside the same transaction as each write. A retry is checked the
same way.

- The same `request_id` with the same text returns the saved slots with
  `replayed` set to `true`.
- The same `request_id` with different text is refused.
- A second question or answer under another `request_id`, or none, is
  refused. Saved text is never replaced.
- An assignment without a working pair gets the same refusal whatever the
  cause. It does not reveal whether another member exists.

If the pair has ended, a retry is refused. `read_my_assignment` still shows
what was saved.

## Revocation

Revoking either member stops new questions and answers in both directions.
The member that is still active keeps reading both of its slots. A revoked
bearer cannot read anything.

The audit log records each peer call with its tool, role, outcome and any
`request_id` that is a [label safe to log](../SECURITY.md#what-the-host-stores).
It never records question or answer text.

## Running a paired trial

Use synthetic data. In this trial each worker knows one fixture count and
needs the other's.

1. Set `enabled = true` and `peer_questions = true` under `[assignments]`,
   then restart Baton.
2. Each worker generates its own token locally, as in the
   [assignment guide](worker-assignments.md). Give the issuer only the digests.
3. The issuer provisions `member-alpha` with `contact` set to
   `member-beta`. It then provisions `member-beta` with `contact` set to
   `member-alpha`. Both use the same goal and grant
   `["checkpoint", "peer_question"]`.
4. Alpha calls `ask_assignment_peer` with
   `question="What is the beta fixture count?"` and
   `request_id="alpha-ask-1"`. Beta asks for the alpha count the same way.
5. Each worker calls `read_my_assignment`, finds the question under
   `incoming`, and calls `answer_assignment_peer` with its count and its own
   `request_id`.
6. Each worker reads again and finds the answer under `outgoing`. Restart
   Baton and read once more to confirm both slots were kept.
7. Revoke both members when the trial ends.

The issuer's arguments for the first member look like this.

```json
{
  "goal_id": "goal-peer-trial",
  "member_id": "member-alpha",
  "assignment_id": "assignment-alpha",
  "objective": "Report both synthetic fixture counts.",
  "allowed_actions": ["checkpoint", "peer_question"],
  "intended_deliverable": "A two-line count report.",
  "acceptance_check": "The report names the alpha and beta counts.",
  "reviewer": "planner",
  "contact": "member-beta",
  "membership_token_digest": "<64 lowercase hex characters>",
  "request_id": "provision-alpha-1"
}
```
