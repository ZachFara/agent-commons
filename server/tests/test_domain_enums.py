"""Literal types in `domain` mirror Postgres enums; these tests keep them in sync."""

from typing import get_args

import psycopg
from psycopg import sql

from commons.domain.entries import EntrySource, EntryStatus, TriggerType
from commons.domain.fallback import FallbackSource
from commons.domain.observations import TaskEventKind
from commons.domain.outcomes import AttributionModel, OutcomeKind, VerdictResult
from commons.domain.prompts import PromptKind
from commons.domain.recoveries import CaptureStatus, CheckKind, MatchKind
from commons.domain.reporters import PRIVACY_DEFAULTS

MIRRORS: dict[str, tuple[str, ...]] = {
    "privacy_default": PRIVACY_DEFAULTS,
    "entry_status": get_args(EntryStatus),
    "entry_source": get_args(EntrySource),
    "entry_trigger": get_args(TriggerType),
    "outcome_kind": get_args(OutcomeKind),
    "prompt_kind": get_args(PromptKind),
    "task_event_kind": get_args(TaskEventKind),
    "attribution_model": get_args(AttributionModel),
    "verdict_result": get_args(VerdictResult),
    "recovery_check_kind": get_args(CheckKind),
    "recovery_match": get_args(MatchKind),
    "capture_status": get_args(CaptureStatus),
    "fallback_source": get_args(FallbackSource),
}


def test_domain_literals_match_postgres_enums(db: psycopg.Connection) -> None:
    for enum, values in MIRRORS.items():
        query = sql.SQL("SELECT unnest(enum_range(NULL::{}))::text").format(sql.Identifier(enum))
        assert tuple(label for (label,) in db.execute(query).fetchall()) == values, enum
