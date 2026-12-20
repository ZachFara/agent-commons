-- Text surfaces (MIT-967, docs/text-surfaces.md): the kinds of text an LLM reads from us besides
-- the server's and the hooks' own. `capture`: the capture fork's prompt and checklist.
-- `injection`: the templates the push paths render entries into. `fallback`: the summarizer
-- prompt over outside text. `judge`: an LLM judge's prompt. The tickets that build each surface
-- record its version on the rows it shaped (`capture_config.capture_prompt_version`,
-- `retrievals.template_version_id`, the judge verdict's `model_version`, fallback entries).
-- New enum values can't be used in the transaction that adds them, and every pending migration
-- runs in one transaction: a later migration must not write these values as literals.
ALTER TYPE prompt_kind ADD VALUE 'capture';
ALTER TYPE prompt_kind ADD VALUE 'injection';
ALTER TYPE prompt_kind ADD VALUE 'fallback';
ALTER TYPE prompt_kind ADD VALUE 'judge';
