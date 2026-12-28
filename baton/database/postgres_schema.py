"""The PostgreSQL schema of one workspace: every authoritative table of `schema.py`, written for PostgreSQL.

`schema.py` says what each table means. Here only what differs is explained, and docs/postgres.md has the inventory.
tests/test_postgres_workspace.py compares both schemas, so a column, key or index added to one alone fails there.

- INTEGER is BIGINT and REAL is DOUBLE PRECISION, since SQLite's are 64-bit. BLOB is BYTEA.
- Every TEXT column has the "C" collation. SQLite compares bytes, and ISO timestamps sort by time only that way.
- An INTEGER PRIMARY KEY is an identity column. It never reuses a value, and a rolled-back write can leave a gap.
- The optional tables are always present, because a runtime role may not create any. Their presence enables nothing.
"""

from __future__ import annotations

import re

# Version 1 is the unversioned five-table proof in `postgres.py`. Raise this with every change to the declarations
# below, and give `postgres_workspace.upgrade_workspace` the step from the version before.
POSTGRES_SCHEMA_VERSION = 2
# The SQLite schema these tables correspond to.
SQLITE_SCHEMA_VERSION = 31

# What a SQLite workspace database holds and this schema leaves out. Each `_fts` name covers its shadow tables and
# triggers too.
NOT_PORTED = {
    "seat_signup": "opt-in self-service registration is available only on the SQLite host",
    "seat_members": "opt-in browser accounts are available only on the SQLite host",
    "schema_version": "baton_workspace holds this schema's own version",
    "messages_fts": "derived from posts, which a PostgreSQL search reads itself",
    "artifacts_fts": "derived from artifact_versions, which a PostgreSQL search reads itself",
    "wiki_fts": "derived from wiki_revisions, which a PostgreSQL search reads itself",
}

_IDENTITY = "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"

# In the order of their foreign keys.
_TABLES = {
    # Identity and authorization.
    "aliases": """
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        skeleton TEXT NOT NULL UNIQUE,
        verifier TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL""",
    "alias_bindings": """
        digest TEXT PRIMARY KEY,
        alias_id TEXT NOT NULL REFERENCES aliases(id),
        expires_at DOUBLE PRECISION NOT NULL,
        issued BIGINT""",
    "alias_claims": """
        credential TEXT NOT NULL,
        name TEXT NOT NULL,
        at DOUBLE PRECISION NOT NULL""",
    "alias_arms": """
        id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK (kind IN ('enrol', 'rekey')),
        target TEXT NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (kind, target)""",
    "core_enrolment": """
        role TEXT PRIMARY KEY,
        alias_id TEXT NOT NULL UNIQUE REFERENCES aliases(id),
        enrolled_at DOUBLE PRECISION NOT NULL,
        unmapped_at DOUBLE PRECISION""",
    "alias_roles": """
        role TEXT PRIMARY KEY,
        alias_id TEXT NOT NULL UNIQUE REFERENCES aliases(id)""",
    "events_targets": """
        grant_id TEXT PRIMARY KEY,
        alias_id TEXT NOT NULL REFERENCES aliases(id),
        authority TEXT NOT NULL,
        bound_at DOUBLE PRECISION NOT NULL""",
    "alias_rekeys": """
        alias_id TEXT NOT NULL REFERENCES aliases(id),
        at DOUBLE PRECISION NOT NULL""",
    "alias_posts": """
        alias_id TEXT NOT NULL REFERENCES aliases(id),
        credential TEXT NOT NULL,
        at DOUBLE PRECISION NOT NULL""",
    # MCP Events records.
    "events_rotations": """
        subscription TEXT NOT NULL,
        owner TEXT NOT NULL,
        at DOUBLE PRECISION NOT NULL""",
    "events_occurrences": """
        wake_id TEXT PRIMARY KEY,
        at DOUBLE PRECISION NOT NULL""",
    "events_outcomes": """
        wake_id TEXT NOT NULL,
        subscription TEXT NOT NULL,
        outcome TEXT NOT NULL,
        PRIMARY KEY (wake_id, subscription)""",
    "events_receipts": """
        at DOUBLE PRECISION NOT NULL,
        wake_id TEXT NOT NULL,
        subscription TEXT NOT NULL,
        owner TEXT NOT NULL,
        outcome TEXT NOT NULL,
        UNIQUE (wake_id, subscription, at)""",
    # Conversations, jobs, posts and mailboxes.
    "conversations": """
        id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE,
        request_digest TEXT NOT NULL,
        title TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_seq BIGINT NOT NULL DEFAULT 0,
        escalated_at TEXT,
        topic TEXT,
        revision BIGINT NOT NULL DEFAULT 0,
        last_activity_at TEXT,
        created_by_alias_id TEXT REFERENCES aliases(id),
        created_by_alias TEXT,
        created_by_alias_code TEXT""",
    "jobs": """
        id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE,
        request_digest TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        state TEXT NOT NULL,
        waiting_on TEXT,
        revision BIGINT NOT NULL,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL""",
    "job_moves": """
        request_id TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        job_id TEXT NOT NULL REFERENCES jobs(id),
        outcome TEXT NOT NULL,
        created_at TEXT NOT NULL""",
    "message_requests": """
        request_id TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        message_id TEXT NOT NULL,
        seq BIGINT,
        seqs TEXT,
        created_at TEXT NOT NULL""",
    # `needs_decision` is a 0 or 1, and INTEGER as in version 1.
    "posts": f"""
        post_key {_IDENTITY},
        id TEXT NOT NULL UNIQUE,
        job_id TEXT REFERENCES jobs(id),
        conversation_id TEXT REFERENCES conversations(id),
        conversation_seq BIGINT,
        sender TEXT,
        author_kind TEXT,
        alias_id TEXT REFERENCES aliases(id),
        alias TEXT,
        alias_code TEXT,
        text TEXT NOT NULL,
        relayed TEXT,
        notice TEXT,
        reply_to TEXT,
        attention TEXT,
        needs_decision INTEGER NOT NULL DEFAULT 0,
        at TEXT NOT NULL,
        CHECK ((conversation_id IS NULL) = (conversation_seq IS NULL)),
        UNIQUE (conversation_id, conversation_seq)""",
    "deliveries": """
        post_id TEXT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
        recipient TEXT NOT NULL,
        seq BIGINT NOT NULL,
        delivered_at TEXT,
        PRIMARY KEY (recipient, seq),
        UNIQUE (post_id, recipient)""",
    "mailboxes": """
        recipient TEXT PRIMARY KEY,
        last_seq BIGINT NOT NULL,
        read_seq BIGINT NOT NULL""",
    "participants": """
        conversation_id TEXT NOT NULL REFERENCES conversations(id),
        role TEXT NOT NULL,
        added_at TEXT NOT NULL,
        PRIMARY KEY (conversation_id, role)""",
    "memberships": """
        conversation_id TEXT NOT NULL REFERENCES conversations(id),
        role TEXT NOT NULL,
        from_seq BIGINT NOT NULL,
        through_seq BIGINT,
        PRIMARY KEY (conversation_id, role, from_seq)""",
    # Resolutions, inspections and relations between posts.
    "post_resolutions": """
        post_id TEXT NOT NULL,
        step BIGINT NOT NULL CHECK (step >= 1),
        action TEXT NOT NULL CHECK (action IN ('open', 'resolve', 'reopen')),
        by_post_id TEXT NOT NULL UNIQUE,
        conversation_id TEXT,
        opened_at TEXT,
        CHECK ((step = 1) = (action = 'open')),
        CHECK ((mod(step, 2) = 0) = (action = 'resolve')),
        CHECK ((step = 1) = (by_post_id = post_id)),
        CHECK ((step = 1) = (conversation_id IS NOT NULL)),
        CHECK ((step = 1) = (opened_at IS NOT NULL)),
        PRIMARY KEY (post_id, step)""",
    "post_inspections": f"""
        seq {_IDENTITY},
        id TEXT NOT NULL UNIQUE,
        workspace TEXT NOT NULL,
        post_id TEXT NOT NULL,
        opening TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('alias', 'role')),
        inspector TEXT NOT NULL,
        through_seq BIGINT NOT NULL CHECK (through_seq >= 1),
        at TEXT NOT NULL,
        UNIQUE (post_id, opening, workspace, kind, inspector)""",
    "post_closes": """
        post_id TEXT NOT NULL,
        opening TEXT NOT NULL,
        by_post_id TEXT NOT NULL UNIQUE,
        clock TEXT NOT NULL,
        ticks BIGINT NOT NULL CHECK (ticks >= 0),
        PRIMARY KEY (post_id, opening)""",
    "post_references": """
        source_post_id TEXT NOT NULL,
        position BIGINT NOT NULL CHECK (position >= 0),
        kind TEXT NOT NULL CHECK (kind IN ('review', 'correction')),
        target_post_id TEXT NOT NULL CHECK (target_post_id != source_post_id),
        source_seq BIGINT NOT NULL CHECK (source_seq >= 1),
        PRIMARY KEY (target_post_id, source_seq),
        UNIQUE (source_post_id, position)""",
    # Topics, reference documents and the workspace's own wiki.
    "topics": """
        path TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT,
        members TEXT NOT NULL DEFAULT '[]',
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        request_id TEXT UNIQUE,
        request_digest TEXT,
        id TEXT NOT NULL UNIQUE""",
    "topic_changes": """
        topic_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        actor TEXT NOT NULL,
        grant_id TEXT,
        before TEXT,
        after TEXT,
        at TEXT NOT NULL""",
    "topic_grants": """
        id TEXT PRIMARY KEY,
        alias_id TEXT NOT NULL,
        topic_id TEXT NOT NULL,
        capabilities TEXT NOT NULL,
        inherit BIGINT NOT NULL,
        expires_at TEXT NOT NULL,
        proposed_by TEXT NOT NULL,
        proposed_at TEXT NOT NULL,
        proposal_expires_at TEXT NOT NULL,
        nonce TEXT NOT NULL,
        digest TEXT NOT NULL,
        authorized_by TEXT,
        authorized_at TEXT,
        authorized_digest TEXT,
        proof_digest TEXT,
        revoked_at TEXT,
        revoked_by TEXT,
        revoke_reason TEXT,
        alias_name_seen TEXT NOT NULL,
        alias_code_seen TEXT NOT NULL,
        topic_path_seen TEXT NOT NULL""",
    "topic_grant_events": f"""
        seq {_IDENTITY},
        grant_id TEXT NOT NULL,
        event TEXT NOT NULL,
        actor TEXT NOT NULL,
        detail TEXT,
        at TEXT NOT NULL""",
    "reference_docs": """
        id TEXT PRIMARY KEY,
        topic_id TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (topic_id, name)""",
    "reference_revisions": """
        doc_id TEXT NOT NULL,
        revision BIGINT NOT NULL CHECK (revision >= 1),
        body TEXT NOT NULL,
        author_role TEXT NOT NULL,
        author_alias_id TEXT,
        author_alias_name TEXT,
        author_alias_code TEXT,
        grant_id TEXT,
        request_id TEXT NOT NULL UNIQUE,
        request_digest TEXT NOT NULL,
        base_revision BIGINT NOT NULL CHECK (base_revision = revision - 1),
        at TEXT NOT NULL,
        PRIMARY KEY (doc_id, revision)""",
    "wiki_pages": f"""
        id {_IDENTITY},
        path TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL""",
    "wiki_revisions": """
        page_id BIGINT NOT NULL,
        revision BIGINT NOT NULL CHECK (revision >= 1),
        body TEXT NOT NULL,
        author_role TEXT NOT NULL,
        author_alias_id TEXT,
        author_alias_name TEXT,
        author_alias_code TEXT,
        restored_from BIGINT CHECK (restored_from BETWEEN 1 AND revision - 1),
        request_id TEXT NOT NULL UNIQUE,
        request_digest TEXT NOT NULL,
        base_revision BIGINT NOT NULL CHECK (base_revision = revision - 1),
        at TEXT NOT NULL,
        PRIMARY KEY (page_id, revision)""",
    # Logs, cursors and wakes.
    "change_log": f"""
        change_seq {_IDENTITY},
        conversation_id TEXT NOT NULL,
        revision BIGINT NOT NULL,
        kind TEXT NOT NULL,
        message_id TEXT,
        role TEXT,
        at TEXT NOT NULL""",
    "log_meta": """
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL""",
    "events": f"""
        pos {_IDENTITY},
        job_id TEXT REFERENCES jobs(id),
        seq BIGINT NOT NULL,
        at TEXT NOT NULL,
        actor TEXT NOT NULL,
        audience TEXT,
        kind TEXT NOT NULL,
        summary TEXT NOT NULL,
        data TEXT NOT NULL,
        UNIQUE (job_id, seq)""",
    "cursors": """
        name TEXT PRIMARY KEY,
        pos BIGINT NOT NULL""",
    "wakes": """
        role TEXT NOT NULL,
        key TEXT NOT NULL,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        lease_until DOUBLE PRECISION NOT NULL,
        attempts BIGINT NOT NULL,
        created_at TEXT NOT NULL,
        finished_at TEXT,
        due_at DOUBLE PRECISION,
        baseline_seq BIGINT,
        ordinal BIGINT,
        claimed_at DOUBLE PRECISION,
        PRIMARY KEY (role, key)""",
    "secretary_summaries": f"""
        cursor {_IDENTITY},
        secretary_id TEXT NOT NULL,
        principal TEXT NOT NULL,
        decision_id TEXT NOT NULL,
        result TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (secretary_id, decision_id)""",
    # Derived summaries, graph snapshots, vectors and their commit receipts.
    "generations": """
        id TEXT PRIMARY KEY,
        producer TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        profile TEXT NOT NULL,
        active BIGINT NOT NULL,
        created_at TEXT NOT NULL,
        watermark_epoch TEXT,
        watermark_seq BIGINT,
        activated_at TEXT,
        deactivated_at TEXT,
        dropped_at TEXT,
        last_write_at TEXT""",
    "batches": """
        id TEXT PRIMARY KEY,
        producer TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        generation TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        manifest TEXT NOT NULL,
        manifest_digest TEXT NOT NULL,
        pages BIGINT NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL""",
    "batch_pages": """
        batch_id TEXT NOT NULL,
        page BIGINT NOT NULL,
        delivered_at TEXT NOT NULL,
        PRIMARY KEY (batch_id, page)""",
    "artifact_versions": """
        id TEXT PRIMARY KEY,
        producer TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        generation TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        version BIGINT NOT NULL,
        body TEXT NOT NULL,
        citations TEXT NOT NULL,
        covered_through_seq BIGINT NOT NULL,
        source_revision BIGINT NOT NULL,
        state TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (producer, scope_id, generation, conversation_id, kind, version)""",
    "artifact_inputs": """
        version_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        from_seq BIGINT NOT NULL,
        to_seq BIGINT NOT NULL""",
    "artifact_depends_on": """
        version_id TEXT PRIMARY KEY,
        prior_id TEXT NOT NULL""",
    "graph_snapshots": """
        version_id TEXT PRIMARY KEY REFERENCES artifact_versions(id) ON DELETE CASCADE,
        conversation_id TEXT NOT NULL,
        covered_through_seq BIGINT NOT NULL,
        graph_digest TEXT NOT NULL,
        revision BIGINT NOT NULL,
        snapshot TEXT NOT NULL,
        created_at TEXT NOT NULL""",
    "vectors": """
        generation TEXT NOT NULL,
        item_kind TEXT NOT NULL,
        item_id TEXT NOT NULL,
        model TEXT NOT NULL,
        dim BIGINT NOT NULL,
        data BYTEA NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (generation, item_kind, item_id)""",
    "vector_skips": """
        generation TEXT NOT NULL,
        item_kind TEXT NOT NULL,
        item_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        PRIMARY KEY (generation, item_kind, item_id)""",
    "commit_requests": """
        producer TEXT NOT NULL,
        request_id TEXT NOT NULL,
        digest TEXT NOT NULL,
        receipt TEXT NOT NULL,
        committed_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        PRIMARY KEY (producer, request_id)""",
    # The browser seat.
    "seat_sessions": """
        digest TEXT PRIMARY KEY,
        role TEXT NOT NULL,
        authority TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        last_seen DOUBLE PRECISION NOT NULL,
        ended_at DOUBLE PRECISION,
        end_reason TEXT""",
    "seat_prelogin": """
        digest TEXT PRIMARY KEY,
        expires_at DOUBLE PRECISION NOT NULL,
        ended_at DOUBLE PRECISION,
        end_reason TEXT""",
    "seat_receipts": """
        digest TEXT PRIMARY KEY,
        session TEXT NOT NULL,
        role TEXT NOT NULL,
        start_seq BIGINT NOT NULL,
        last_seq BIGINT NOT NULL,
        expires_at DOUBLE PRECISION NOT NULL,
        ended_at DOUBLE PRECISION,
        end_reason TEXT""",
    "seat_requests": """
        request_id TEXT PRIMARY KEY,
        session TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        sent_at DOUBLE PRECISION,
        holders BIGINT NOT NULL DEFAULT 0,
        ended_at DOUBLE PRECISION,
        end_reason TEXT""",
    # Worker assignments, result review and peer questions. Optional on SQLite.
    "worker_goals": """
        goal_id TEXT PRIMARY KEY,
        issuer TEXT NOT NULL,
        created_at TEXT NOT NULL""",
    "worker_memberships": """
        member_id TEXT PRIMARY KEY,
        goal_id TEXT NOT NULL REFERENCES worker_goals(goal_id),
        issuer TEXT NOT NULL,
        proof_digest TEXT NOT NULL UNIQUE,
        active BIGINT NOT NULL CHECK (active IN (0, 1)),
        created_at TEXT NOT NULL""",
    "worker_assignments": """
        assignment_id TEXT PRIMARY KEY,
        goal_id TEXT NOT NULL REFERENCES worker_goals(goal_id),
        member_id TEXT NOT NULL UNIQUE REFERENCES worker_memberships(member_id),
        issuer TEXT NOT NULL,
        objective TEXT NOT NULL,
        allowed_actions TEXT NOT NULL,
        intended_deliverable TEXT NOT NULL,
        acceptance_check TEXT NOT NULL,
        reviewer TEXT NOT NULL,
        contact TEXT NOT NULL,
        revision BIGINT NOT NULL CHECK (revision >= 1),
        checkpoint TEXT,
        checkpoint_revision BIGINT NOT NULL CHECK (checkpoint_revision >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL""",
    "worker_operations": """
        principal TEXT NOT NULL,
        request_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        result TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (principal, kind, request_id)""",
    "worker_result_submissions": """
        submission_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL REFERENCES worker_assignments(assignment_id),
        assignment_revision BIGINT NOT NULL CHECK (assignment_revision >= 1),
        submission_revision BIGINT NOT NULL CHECK (submission_revision >= 1),
        artifact TEXT NOT NULL,
        evidence TEXT NOT NULL,
        submitted_at TEXT NOT NULL,
        UNIQUE (assignment_id, submission_revision)""",
    "worker_result_verdicts": """
        submission_id TEXT PRIMARY KEY REFERENCES worker_result_submissions(submission_id),
        reviewer TEXT NOT NULL,
        verdict TEXT NOT NULL CHECK (verdict IN ('accepted', 'changes_requested')),
        correction TEXT,
        reviewed_at TEXT NOT NULL""",
    "worker_peer_questions": """
        assignment_id TEXT PRIMARY KEY REFERENCES worker_assignments(assignment_id),
        peer_assignment_id TEXT NOT NULL UNIQUE REFERENCES worker_assignments(assignment_id),
        question TEXT NOT NULL,
        request_id TEXT,
        request_digest TEXT NOT NULL,
        asked_at TEXT NOT NULL,
        CHECK (peer_assignment_id <> assignment_id)""",
    "worker_peer_answers": """
        assignment_id TEXT PRIMARY KEY REFERENCES worker_peer_questions(assignment_id),
        answer TEXT NOT NULL,
        request_id TEXT,
        request_digest TEXT NOT NULL,
        answered_at TEXT NOT NULL""",
    # The For You read and its local impressions. Optional on SQLite.
    "for_you_places": """
        alias_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        seen_seq BIGINT NOT NULL CHECK (seen_seq >= 0),
        posted BIGINT NOT NULL CHECK (posted IN (0, 1)),
        moved_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (alias_id, conversation_id)""",
    "for_you_offers": """
        alias_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        receipt TEXT NOT NULL,
        after_seq BIGINT NOT NULL CHECK (after_seq >= 0),
        through_seq BIGINT NOT NULL CHECK (through_seq >= after_seq),
        posted BIGINT NOT NULL CHECK (posted IN (0, 1)),
        offered_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (alias_id, conversation_id)""",
    "for_you_impressions": f"""
        id {_IDENTITY},
        alias_id TEXT NOT NULL,
        batch TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        seq BIGINT NOT NULL,
        position BIGINT NOT NULL,
        policy TEXT NOT NULL,
        reason TEXT NOT NULL,
        age_in_posts BIGINT NOT NULL,
        first_visit BIGINT NOT NULL,
        preview_bytes BIGINT NOT NULL,
        shown_at DOUBLE PRECISION NOT NULL,
        acknowledged_at DOUBLE PRECISION,
        search_at DOUBLE PRECISION,
        history_at DOUBLE PRECISION,
        opened_at DOUBLE PRECISION,
        open_via TEXT,
        replied_at DOUBLE PRECISION,
        reply_id TEXT""",
}

_UNIQUE_INDEXES = {
    "alias_bindings_by_issue": "alias_bindings (alias_id, issued)",
    "memberships_open": "memberships (conversation_id, role) WHERE through_seq IS NULL",
}
_INDEXES = {
    "alias_bindings_by_alias": "alias_bindings (alias_id, expires_at)",
    "events_receipts_by_time": "events_receipts (at)",
    "posts_rate_window": "posts (conversation_id, at) WHERE sender IS NOT NULL",
    "secretary_summaries_by_principal": "secretary_summaries (principal, cursor)",
    "generations_by_producer": "generations (producer, active)",
    "open_batches_by_producer": "batches (producer, expires_at) WHERE state = 'open'",
    "open_batches_by_generation": "batches (generation, expires_at) WHERE state = 'open'",
    "artifact_inputs_by_seq": "artifact_inputs (conversation_id, from_seq, to_seq)",
    "artifact_inputs_by_version": "artifact_inputs (version_id)",
    "commits_by_producer_time": "commit_requests (producer, committed_at)",
    "post_resolutions_opened": "post_resolutions (opened_at, post_id) WHERE step = 1",
    "post_resolutions_opened_in": "post_resolutions (conversation_id, opened_at, post_id) WHERE step = 1",
    "posts_by_parent": "posts (reply_to, conversation_seq) WHERE reply_to IS NOT NULL",
    "post_references_by_kind": "post_references (target_post_id, kind, source_seq, source_post_id)",
    "events_by_audience": "events (audience, pos)",
    "pending_wake_deadline": "wakes (lease_until) WHERE status = 'pending'",
    "seat_prelogin_by_expiry": "seat_prelogin (expires_at)",
    "seat_receipts_by_session": "seat_receipts (session)",
    "seat_requests_by_session": "seat_requests (session)",
    "for_you_lookup": "for_you_impressions (alias_id, message_id)",
    "for_you_batch": "for_you_impressions (batch, alias_id, conversation_id)",
    "for_you_expiry": "for_you_impressions (shown_at)",
}


def _table(name: str, columns: str) -> str:
    return re.sub(r"\bTEXT\b", 'TEXT COLLATE "C"', f"CREATE TABLE {name} ({columns})")


# Each table, index and view that corresponds to a SQLite one, by name.
TABLES = {name: _table(name, columns) for name, columns in _TABLES.items()}
INDEXES = {name: f"CREATE UNIQUE INDEX {name} ON {on}" for name, on in _UNIQUE_INDEXES.items()} | {
    name: f"CREATE INDEX {name} ON {on}" for name, on in _INDEXES.items()
}
VIEWS = {
    "messages": """CREATE VIEW messages AS
        SELECT p.id, p.job_id, p.conversation_id, p.conversation_seq, p.sender, p.author_kind,
               p.alias_id, p.alias, p.alias_code, d.recipient, d.seq, p.text, p.relayed, p.notice,
               p.reply_to, p.attention, p.needs_decision, COALESCE(d.delivered_at, p.at) AS at
          FROM deliveries d JOIN posts p ON p.id = d.post_id"""
}

# Which workspace this schema is, in one row that only its owner may write. `installation_id` is random and never
# changes. `catalogue_digest` is the shape the owner left, which every open compares with the shape it finds.
WORKSPACE_TABLE = _table(
    "baton_workspace",
    """
        singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        workspace TEXT NOT NULL,
        installation_id TEXT NOT NULL,
        schema_version BIGINT NOT NULL,
        runtime_role TEXT NOT NULL,
        catalogue_digest TEXT NOT NULL,
        installed_at TEXT NOT NULL,
        upgraded_from BIGINT""",
)

# A clean installation, in order.
STATEMENTS = (*TABLES.values(), WORKSPACE_TABLE, *INDEXES.values(), *VIEWS.values())
