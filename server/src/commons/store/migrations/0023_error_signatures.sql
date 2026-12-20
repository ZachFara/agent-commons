-- Error signatures (DESIGN.md §5): a failed test run's task event carries
-- data.error_signature = {error_type, message_template, library, hash, version}, never the
-- output. The hash is the shared key for matching attempts, push retrieval at failure time
-- and difficulty ranking, which all look events up by it across tasks, so it gets an
-- expression index; queries must use this same expression. Other event kinds (command runs)
-- carry the signature under the same key and share the index.
CREATE INDEX task_events_error_signature_idx
    ON task_events ((data #>> '{error_signature,hash}'))
    WHERE (data #>> '{error_signature,hash}') IS NOT NULL;
