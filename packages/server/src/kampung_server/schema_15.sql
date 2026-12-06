-- Kampung schema, version 15: whether a session is waiting for the owner to
-- approve a tool call (waiting: what it waits on, one short line; waiting_since:
-- when it began). Reported by the client's hooks, shown to peers as information
-- only, and cleared when someone types in the session or an ended session is
-- revived. Old rows have NULL.
ALTER TABLE sessions ADD COLUMN waiting TEXT;
ALTER TABLE sessions ADD COLUMN waiting_since TEXT;
