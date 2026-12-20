-- Package names known to be public (MIT-970): the registries' top packages, refreshed daily by
-- `commons admin refresh-packages`. Environment generalization keeps only libraries named here
-- (or the one the fix is about) when an entry is written to a shared store. Names are
-- normalized: lowercase, runs of `-_.` as one `-`.
CREATE TABLE public_packages (
    name text PRIMARY KEY,
    source text NOT NULL,  -- which registry list named it: pypi or npm
    refreshed_at timestamptz NOT NULL DEFAULT now()
);
