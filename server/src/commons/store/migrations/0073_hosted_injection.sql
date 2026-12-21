-- A hosted store's own injection config (MIT-1039). The operator sets it with
-- `commons admin injection`: one row for the deployment (reporter_id NULL) and, optionally, one
-- per reporter whose keys replace the deployment's. `injection` has the shape of the config
-- file's `injection` object. No row means the note's defaults. A client's own config can only
-- narrow what this allows.
CREATE TABLE injection_settings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    reporter_id uuid REFERENCES reporters (id) ON DELETE CASCADE,
    injection jsonb NOT NULL CHECK (jsonb_typeof(injection) = 'object'),
    UNIQUE NULLS NOT DISTINCT (reporter_id)
);
CREATE TRIGGER injection_settings_set_updated_at BEFORE UPDATE ON injection_settings
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
