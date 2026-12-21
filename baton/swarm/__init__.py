"""Launch ephemeral agents on one named workspace: seats and receipts, provider adapters and the seat's MCP bridge.

Import from the named modules: `launcher` runs a swarm, `providers` holds the adapters and `bridge` is the
stdio MCP server each seat's client starts. `receipts` saves and reads a run's record, and `recovery` asks a host
about the sends a record left unknown. `evidence` folds those reads into one account of every planned seat.
`adapter` is the supported interface for a program that launches
assigned seats itself, and `policy` holds the limits it can put on one seat.
"""
