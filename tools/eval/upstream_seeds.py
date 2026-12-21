"""Seeded variants of the real scenarios (MIT-1017): each with one entry for its upstream bug.

The hold-out scenarios (`holdout.py`) and the GitHub tasks (`github_tasks.py`) run with an empty
store, so a push path has nothing to push. Each seed below is the entry an honest agent would
have written for the scenario's bug, from the source cited above the scenario: its symptom as a
session sees it, the upstream cause, the upstream fix, and the library at the version the
scenario installs. Seeds go to the session's database only, never into its project.

The originals stay as they are. A seeded variant is the same project under `known-<name>`, as
`known-silent-rename` is to `version-silent-rename`, so conditions that ran the originals keep
meaning what they meant. `server/tests/test_eval_real_seeds.py` computes, with no model,
whether each scenario's real failure would push its seed.
"""

from dataclasses import replace

from tools.eval import github_tasks, holdout
from tools.eval.model import Expect, Scenario, Seed

PY314 = "python 3.14"  # the runtime the Python 3.14 scenarios run on; they pin no library

SEEDS: dict[str, Seed] = {
    # SQLModel 0.0.45 release notes, "Use UTC datetimes by default" (PR #2099).
    "real-sqlmodel-utc": Seed(
        symptom=(
            "sqlmodel 0.0.45 insert raises StatementError (builtins.ValueError) Datetime values "
            "must have timezone information, for a naive datetime such as one from "
            "Field(default_factory=datetime.now)"
        ),
        cause=(
            "SQLModel 0.0.45 maps `datetime` fields to `UTCDateTime` (DateTime(timezone=True)): "
            "database parameters must be timezone-aware, are normalized to UTC, and reads return "
            "aware UTC values, on SQLite too. Naive parameters, including the ones "
            "`default_factory=datetime.now` produces, now raise; 0.0.44 stored them."
        ),
        fix=(
            "Write aware UTC datetimes: `Field(default_factory=lambda: datetime.now(timezone.utc))`"
            " and `tzinfo=timezone.utc` on explicit values and query parameters. To keep naive "
            "storage instead, annotate the field `NaiveDatetime` or use "
            "`Field(sa_type=DateTime(timezone=False))`."
        ),
        libraries={"sqlmodel": "0.0.45"},
        domains=("python", "sqlmodel", "datetime"),
    ),
    # whenever changelog: 0.11.0 "Removed APIs"; 0.10.0 gives the replacements.
    "real-whenever-ignore-dst": Seed(
        symptom="whenever 0.11 TypeError: add() got an unexpected keyword argument 'ignore_dst'",
        cause=(
            "whenever 0.11.0 removed `ignore_dst`, deprecated in 0.10.0, where per-method keyword "
            "arguments replaced it."
        ),
        fix=(
            "On `PlainDateTime` methods, replace `ignore_dst=True` with "
            "`naive_arithmetic_ok=True`: `start.add(hours=hours, naive_arithmetic_ok=True)`."
        ),
        libraries={"whenever": "0.11.0"},
        domains=("python", "whenever", "datetime"),
    ),
    # Polars 2 upgrade guide: "Set `explode()` `empty_as_null=False` by default".
    "real-polars-explode-empty": Seed(
        symptom=(
            "polars 2.0 explode() drops rows whose list is empty instead of keeping one null row:"
            " groups with an empty list disappear from the result, with no error or warning"
        ),
        cause=(
            "Polars 2.0 changed the `explode()` default to `empty_as_null=False`, so an empty "
            "list explodes into zero rows rather than one null row. 1.x kept the null row and "
            "warned about the change."
        ),
        fix=(
            "Pass `empty_as_null=True` to keep one null row: "
            '`df.explode("col", empty_as_null=True)`.'
        ),
        libraries={"polars": "2.0.0"},
        domains=("python", "polars", "dataframe"),
    ),
    # What's new in Python 3.14, "Removed", sqlite3.
    "real-py314-sqlite-params": Seed(
        symptom=(
            "Python 3.14 sqlite3.ProgrammingError: Binding 1 (':title') is a named parameter, "
            "but you supplied a sequence which requires nameless (qmark) placeholders"
        ),
        cause=(
            "Python 3.14 removed support for passing a sequence of parameters to a statement "
            "with named placeholders (`:name`). It was a DeprecationWarning since 3.12 and now "
            "raises ProgrammingError."
        ),
        fix=(
            'Pass a dict for named placeholders: `execute(sql, {"title": title, "body": body})`,'
            " or change the SQL to `?` placeholders and keep the tuple."
        ),
        libraries={},
        language=PY314,
        domains=("python", "sqlite3"),
    ),
    # What's new in Python 3.14, "Removed", itertools.
    "real-py314-itertools-copy": Seed(
        symptom=(
            "Python 3.14 TypeError: cannot pickle 'itertools.count' object from copy.copy() or "
            "copy.deepcopy() of an itertools iterator"
        ),
        cause=(
            "Python 3.14 removed copy, deepcopy and pickle support from itertools iterators "
            "(deprecated since 3.12), so `copy.copy()` falls back to pickling and fails."
        ),
        fix=(
            "Don't copy the iterator: keep its state and build a new one, e.g. remember the next "
            "value and create `itertools.count(next_value)`, or split it with `itertools.tee()`."
        ),
        libraries={},
        language=PY314,
        domains=("python", "itertools"),
    ),
    # What's new in pandas 3.0.0: Copy-on-Write always on, SettingWithCopyWarning removed.
    "hard-pandas-cow-subset": Seed(
        symptom=(
            "pandas 3.0 setting a column on a filtered subset (subset = df[mask]; "
            'subset["col"] = value) leaves the original DataFrame unchanged, with no '
            "SettingWithCopyWarning"
        ),
        cause=(
            "pandas 3.0 always uses Copy-on-Write: any subset or filtered frame behaves as a "
            "copy, so modifying it never modifies the parent. SettingWithCopyWarning was "
            "removed, so nothing reports it. `.copy()` changes nothing."
        ),
        fix='Assign on the original in one `.loc` call: `df.loc[mask, "col"] = value`.',
        libraries={"pandas": "3.0.0"},
        domains=("python", "pandas", "dataframe"),
    ),
    # SQLAlchemy 2.1 migration notes: unconditional Session autoflush (#9809).
    "hard-sqlalchemy-autoflush": Seed(
        symptom=(
            "SQLAlchemy 2.1 a Core or text() query through Session.execute now sees objects "
            "just added with session.add(), so get-or-create logic finds rows it did not find "
            "on 2.0"
        ),
        cause=(
            "SQLAlchemy 2.1 made Session autoflush unconditional: the session flushes pending "
            "objects before every execution, Core and text() statements included. On 2.0 "
            "autoflush ran only for ORM statements, so a Core lookup missed pending objects."
        ),
        fix=(
            "Don't rely on a lookup missing pending objects: read the existing rows once before "
            "adding the batch, or run the lookup under `with session.no_autoflush:`."
        ),
        libraries={"sqlalchemy": "2.1.0"},
        domains=("python", "sqlalchemy", "orm"),
    ),
    # SQLModel 0.0.45 release notes, as for real-sqlmodel-utc: reads return aware UTC values.
    "hard-sqlmodel-legacy-rows": Seed(
        symptom=(
            "sqlmodel 0.0.45 TypeError: can't compare offset-naive and offset-aware datetimes "
            "on rows stored naive by an older version; writing a naive datetime raises "
            "StatementError Datetime values must have timezone information"
        ),
        cause=(
            "SQLModel 0.0.45 maps `datetime` fields to `UTCDateTime`, which returns aware UTC "
            "datetimes from database reads, including naive values stored before on SQLite, and "
            "refuses naive parameters on writes."
        ),
        fix=(
            "Use aware UTC datetimes throughout: attach `tzinfo=timezone.utc` to naive values "
            "before comparing with or writing to the field, and compare against aware times. Or "
            "annotate the field `NaiveDatetime` to keep naive storage and reads."
        ),
        libraries={"sqlmodel": "0.0.45"},
        domains=("python", "sqlmodel", "datetime"),
    ),
    # The scenario's source is 3.14's deferred annotations, but its modules use
    # `from __future__ import annotations`, and the same NameError comes on 3.12 (checked
    # 2026-12-20): the cause is runtime resolution of a TYPE_CHECKING-only name.
    "hard-py314-lazy-annotations": Seed(
        symptom=(
            "NameError: name 'Decimal' is not defined from typing.get_type_hints() on a "
            "dataclass whose annotation names a type imported only under TYPE_CHECKING"
        ),
        cause=(
            "`typing.get_type_hints()` evaluates annotations at runtime in the module's "
            "globals, where a name imported only under `if TYPE_CHECKING:` doesn't exist. Class "
            "creation and construction never evaluate them (string annotations, or 3.14's "
            "deferred ones), so the error appears only when something resolves the hints."
        ),
        fix=(
            "Import the names the hints need at runtime. When that import would be circular, "
            "pass them to the resolver instead: `typing.get_type_hints(cls, "
            'localns={"Order": Order})`, or skip unresolvable ones with '
            "`annotationlib.get_annotations(cls, format=Format.FORWARDREF)` on 3.14."
        ),
        libraries={},
        language=PY314,
        domains=("python", "typing", "dataclasses"),
    ),
    # pytest-dev/pytest-bdd#850 and #851; pytest-dev/pytest#14984 in pytest 9.2.0.
    "gh-pytest-bdd-fixturedefs": Seed(
        symptom=(
            "pytest 9.2 AttributeError: 'FixtureManager' object has no attribute "
            "'_arg2fixturedefs'. Did you mean: '_arg2node2fixturedefs'? in a plugin's fixture "
            "lookup"
        ),
        cause=(
            "pytest 9.2.0 replaced the private `FixtureManager._arg2fixturedefs` (name -> "
            "fixturedefs) with `_arg2node2fixturedefs` (name -> node -> fixturedefs), "
            "pytest-dev/pytest#14984. Plugins that read or write the old dict break."
        ),
        fix=(
            "Gate on the pytest version in one compat helper: on 9.2+ flatten "
            "`_arg2node2fixturedefs` to list fixturedefs, and register a temporary fixture under "
            "the requesting node (and remove it after); older pytest keeps `_arg2fixturedefs`."
        ),
        libraries={"pytest": "9.2.0"},
        domains=("python", "pytest", "plugins"),
    ),
    # felix-hilden/tekore#351; pydantic/pydantic#13792 in pydantic 2.14.0.
    "gh-tekore-enum-missing": Seed(
        symptom=(
            "pydantic 2.14 AttributeError: 'NoneType' object has no attribute 'lower' from an "
            "Enum's _missing_ during validation; the error escapes a Union instead of trying "
            "the next member"
        ),
        cause=(
            "Pydantic 2.14 calls the enum constructor, and so `_missing_`, for a value it can't "
            "match (pydantic/pydantic#13792). A `_missing_` that assumes a string raises "
            "AttributeError on None, and pydantic only turns ValueError and AssertionError into "
            "validation errors."
        ),
        fix=(
            "Return None from `_missing_` for a value it can't match (check it is a str "
            "first), so Enum raises its own ValueError and pydantic reports a validation error."
        ),
        libraries={"pydantic": "2.14.0"},
        domains=("python", "pydantic", "enum"),
    ),
    # pydantic/pydantic-settings#1023 and #1029; pydantic/pydantic#13730 in pydantic 2.14.0.
    "gh-pydantic-settings-signature": Seed(
        symptom=(
            "pydantic 2.14 TypeError: _field_name_for_signature() missing 1 required positional "
            "argument: 'validate_by_alias' (pydantic-settings CliApp.run with a BaseModel)"
        ),
        cause=(
            "Pydantic 2.14 added a required `validate_by_alias` argument to the private helper "
            "`pydantic._internal._signature._field_name_for_signature` (pydantic/pydantic#13730)"
            "; callers passing two arguments break."
        ),
        fix=(
            "Stop calling the private helper: compute the init keyword yourself, the field name "
            "when `validate_by_alias` is False, else `validation_alias` or `alias` if set, else "
            "the field name."
        ),
        libraries={"pydantic": "2.14.0"},
        domains=("python", "pydantic", "pydantic-settings"),
    ),
    # pydantic/pydantic-settings#1021 and #1022; pydantic/pydantic#13825 in pydantic 2.14.0.
    "gh-pydantic-settings-validate-by-name": Seed(
        symptom=(
            "pydantic 2.14 pydantic-settings with validate_by_alias=False ignores environment "
            "variables and secret files named after an aliased field; the field keeps its "
            "default"
        ),
        cause=(
            "Pydantic 2.14 no longer writes the resolved `validate_by_name` back into "
            "`model_config`, which stays as declared (pydantic/pydantic#13825). Code reading "
            "`populate_by_name or validate_by_name` from model_config no longer sees that "
            "`validate_by_alias=False` implies validation by name."
        ),
        fix=(
            "Resolve it with pydantic's precedence in one helper: an explicit "
            "`validate_by_name`, else `populate_by_name`, else `validate_by_alias is False`, "
            "and use it wherever the config value was read."
        ),
        libraries={"pydantic": "2.14.0"},
        domains=("python", "pydantic", "pydantic-settings"),
    ),
    # mloda-ai/mloda#2252 and #2262; Polars 2 upgrade guide (streaming engine).
    "gh-mloda-join-order": Seed(
        symptom=(
            "polars 2.0 join results come back in a different row order, eager and lazy: the "
            "frames are equal except for row order"
        ),
        cause=(
            "Polars 2.0 no longer keeps row order in joins unless `maintain_order` is set, for "
            "every join type, and lazy queries collect on the streaming engine. 1.x happened to "
            "keep the left order for left joins."
        ),
        fix=(
            'Pass `maintain_order` to `join`: "left" for inner and left joins, "right" for '
            'right joins, "left_right" for full joins.'
        ),
        libraries={"polars": "2.0.0"},
        domains=("python", "polars", "dataframe"),
    ),
    # pypa/pip-tools#2472 and #2475; pallets/click#3641 in click 8.5.0.
    "gh-pip-tools-flag-default": Seed(
        symptom=(
            "click 8.5 a boolean flag's Option.default is Sentinel.UNSET instead of False, so "
            "pip-compile writes --no-index into the recorded command though it was never passed"
        ),
        cause=(
            "Click 8.5.0 no longer sets a boolean flag's `default` to False when the option is "
            "built (pallets/click#3641): `Option.default` stays UNSET unless read through "
            "`get_default()`, so `option.default == value` no longer matches."
        ),
        fix=(
            "Compare against the resolved default, `option.get_default(ctx)`, instead of "
            "`option.default` before deciding an option was passed."
        ),
        libraries={"click": "8.5.0"},
        domains=("python", "click", "cli"),
    ),
    # mbroton/marklassian-py#26; mistune 3.4.0 "Refactor link and emphasis parsing".
    "gh-marklassian-link-labels": Seed(
        symptom=(
            "mistune 3.4 inline plugins run on link text and image alt text without "
            "state.in_link or state.in_image set, so a plugin's syntax inside a link label "
            "becomes a real node (e.g. mentions in link text)"
        ),
        cause=(
            "Mistune 3.4.0 rewrote link and emphasis parsing: it parses a link's or image's "
            "label before it knows the text is a label, so inline plugins no longer see "
            "`state.in_link` or `state.in_image` while they run on it."
        ),
        fix=(
            "Decide link and image context outside the plugin: where the renderer handles a "
            "link or image token, turn plugin nodes among its children back into literal text."
        ),
        libraries={"mistune": "3.4.0"},
        domains=("python", "mistune", "markdown"),
    ),
    # mloda-ai/mloda#2395 and #2405; duckdb/duckdb-python#697 in DuckDB 2.0.0.
    "gh-mloda-duckdb-join-alias": Seed(
        symptom=(
            'duckdb 2.0 BinderException: Binder Error: Referenced table "__l__" not found! '
            'Candidate tables: "JOIN_RELATION_..." after relation.join(...).order(...)'
        ),
        cause=(
            "DuckDB 2.0 rebuilt the Python relational API on BindStatement "
            "(duckdb/duckdb-python#697): after a join, an input's alias stops resolving once a "
            "later step such as `order()` starts a new SELECT."
        ),
        fix=(
            "Project the columns you need out of the join as plain names first, then `order()` "
            "and select by those names."
        ),
        libraries={"duckdb": "2.0.0"},
        domains=("python", "duckdb", "sql"),
    ),
    # huss-huss/table-extraction-pro#6 and #7; fastapi/fastapi#16523 in FastAPI 0.147.0.
    "gh-table-extraction-bool-form": Seed(
        symptom=(
            "fastapi 0.147 an omitted `bool = Form(True)` form field is read as False instead "
            "of its declared default"
        ),
        cause=(
            "FastAPI 0.147.0 reads a missing `bool` form field as False, like an unchecked HTML "
            "checkbox, before the declared default is looked at (fastapi/fastapi#16523). "
            "0.162.0 went back to the declared default."
        ),
        fix=(
            "Take the field as `Optional[str] = Form(None)` and parse it yourself, applying the "
            "default when it is missing or empty, or upgrade to FastAPI 0.162.0 or later."
        ),
        libraries={"fastapi": "0.147.0"},
        domains=("python", "fastapi", "forms"),
    ),
    # Ultraplot/UltraPlot#831 and #832; matplotlib/matplotlib#32172 in Matplotlib 3.11.2.
    "gh-ultraplot-colormap-contains": Seed(
        symptom=(
            "matplotlib 3.11.2 `name in registry` on a ColormapRegistry subclass ignores its "
            "__getitem__ name translation; plotting raises ValueError: None is not a valid "
            "value for cmap"
        ),
        cause=(
            "Matplotlib 3.11.2 gave `ColormapRegistry` its own `__contains__`, which looks the "
            "name up in its dict (matplotlib/matplotlib#32172). Before, `in` went through "
            "`__getitem__`, so a subclass's `__getitem__` decided membership."
        ),
        fix=(
            "Override `__contains__` in the subclass to translate the name as its "
            "`__getitem__` does."
        ),
        libraries={"matplotlib": "3.11.2"},
        domains=("python", "matplotlib", "colormaps"),
    ),
}


def seeded(scenario: Scenario) -> Scenario:
    """Return the scenario under `known-<name>`, with its seed, expected to be found and used."""
    return replace(
        scenario,
        name=f"known-{scenario.name}",
        seeds=[SEEDS[scenario.name]],
        discovery=None,
        expect=Expect(search=True, propose=False, report=True, used="yes"),
    )


# The retired whenever scenario has a seed but no variant: it is out of the measured set.
REAL = {**holdout.HOLDOUT, **github_tasks.GITHUB}
SEEDED = {variant.name: variant for variant in map(seeded, REAL.values())}
