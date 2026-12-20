-- Keyed hashes (MIT-983): each reporter gets a random secret the server keys the hashes it
-- makes itself with: test ids and command keys an older client sent unhashed or unkeyed. Two
-- random UUIDs give 32 bytes from Postgres's strong random source; a volatile default fills
-- every existing row with its own.
ALTER TABLE reporters ADD COLUMN hash_key bytea NOT NULL
    DEFAULT decode(replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', ''), 'hex');
