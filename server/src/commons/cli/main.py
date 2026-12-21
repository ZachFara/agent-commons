"""Entry point for the `commons` command."""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from commons.cli import onboarding
from commons.cli.hooks import HANDLERS, run_hook, send_survival
from commons.domain.agreement import LABELS
from commons.domain.corrections import (
    CORRECTION_FIELDS,
    CORRECTION_TABLES,
    Correction,
    CorrectionField,
    CorrectionTable,
    parse_value,
)
from commons.domain.errors import (
    InvalidInputError,
    NotFoundError,
    NotInitializedError,
    NotPermittedError,
    RateLimitedError,
    StoreUnavailableError,
)
from commons.domain.holdout import Comparison
from commons.domain.injection import HOLDOUT_RATE, PUSH_PATHS, Cue, push_path
from commons.domain.keys import KEY_SCOPES, KeyInfo, KeyOptions, KeyScope, parse_duration
from commons.domain.outcomes import DECISIVE_RESULTS
from commons.domain.reporters import PRIVACY_DEFAULTS, PrivacyDefault, anonymous_id
from commons.domain.reviews import REVIEW_DECISIONS, ReviewDecision, ReviewRequest
from commons.domain.search import MAX_LIMIT, SearchRequest
from commons.domain.trust import ROLES
from commons.service import (
    agreement,
    anchors,
    capture,
    contributors,
    corrections,
    decay,
    deletions,
    doctor,
    environments,
    fallback,
    holdout,
    judge,
    keys,
    purges,
    ranking,
    relevance,
    replay,
    rescan,
    retention,
    reviews,
    seeds,
    survival,
    trust,
)
from commons.service import injection as injection_service
from commons.service import search as search_service
from commons.service import status as status_service
from commons.service.hook_client import (
    LocalBackend,
    RemoteBackend,
    observed_environment,
    remote_client,
)
from commons.service.hook_install import (
    default_settings_path,
    install_hooks,
    set_claude_md_block,
)
from commons.service.identity import (
    acting_as,
    active_store,
    configured_capture,
    configured_injection,
    configured_replay,
    holdout_zero_ignored,
    hosted_server_or_none,
    init_reporter,
    save_server,
    store_label,
)
from commons.store import insights
from commons.store.connection import connect
from commons.store.fallback import source_rates
from commons.store.migrate import apply_migrations
from commons.store.reporters import find_reporter


def _migrate(_args: argparse.Namespace) -> int:
    with connect() as conn:
        applied = apply_migrations(conn)
    for name in applied:
        sys.stdout.write(f"applied {name}\n")
    if not applied:
        sys.stdout.write("database is up to date\n")
    return 0


def _init_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pseudonym",
        help="Handle to report under, no email. Default: this machine's, else a random ID.",
    )
    parser.add_argument(
        "--privacy",
        choices=PRIVACY_DEFAULTS,
        default="entry",
        help="Default privacy mode (DESIGN.md section 6). Default: entry.",
    )


def _init(args: argparse.Namespace) -> int:
    privacy = cast("PrivacyDefault", args.privacy)
    with connect() as conn:
        result = init_reporter(conn, args.pseudonym, privacy)
        added = seeds.load_seeds(conn)
    sys.stdout.write(
        f"reporter {result.pseudonym} ready (privacy default: {privacy}); "
        f"identity written to {result.config_path}\n"
        + onboarding.capture_notice(result.config_path)
    )
    if added:
        sys.stdout.write(f"added {added} seed entries\n")
    return 0


def _review_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("entry_id", type=UUID, help="Entry to review.")
    parser.add_argument("decision", choices=REVIEW_DECISIONS)
    parser.add_argument("--reason", help="Why. Required when rejecting.")


def _review(args: argparse.Namespace) -> int:
    request = ReviewRequest(
        entry_id=args.entry_id,
        decision=cast("ReviewDecision", args.decision),
        reason=args.reason,
        source="human",
    )
    with connect() as conn:
        result = reviews.review(conn, request)
    sys.stdout.write(f"entry {request.entry_id}: {result.status} (human reviewed)\n")
    return 0


def _pending(_args: argparse.Namespace) -> int:
    with connect() as conn:
        entries = reviews.pending(conn)
    for entry in entries:
        sys.stdout.write(
            f"{entry.entry_id}  {entry.status:<8}  {entry.created_at:%Y-%m-%d}  "
            f"{entry.proposed_by_model}  {entry.agent_reviews} agent review(s)\n"
            f"  symptom: {entry.symptom}\n  cause:   {entry.cause}\n"
            f"  fix:     {entry.fix}\n"
            + (f"  docs say: {entry.docs_say} (correction)\n" if entry.docs_say else "")
            + _pushed_on(entry.observed_signature)
            + "\n"
        )
    sys.stdout.write(f"{len(entries)} entries awaiting human review\n")
    return 0


def _pushed_on(observed: dict[str, str] | None) -> str:
    """Return the error a captured entry is pushed on, as the hooks saw it (MIT-1043)."""
    if observed is None:
        return ""
    error = ": ".join(
        part for part in (observed["error_type"], observed["message_template"]) if part
    )
    return f"  pushed on: {error} (observed at capture)\n"


def _status(_args: argparse.Namespace) -> int:
    # The store goes first, before the database is reached, so it shows even when that fails.
    store, local = active_store(), store_label(None)
    unset = "none configured; run `commons init` (local) or `commons join` (hosted)"
    sys.stdout.write(f"store: {store or unset}\n")
    if store != local:  # the statistics are always the local database's
        sys.stdout.write(f"statistics from: {local}\n")
    with connect() as conn:
        result = status_service.status(conn)
    counts = ", ".join(f"{count} {status}" for status, count in result.entries_by_status.items())
    lines = [
        f"entries: {counts}",
        f"awaiting human review: {result.awaiting_human_review}",
        (
            f"last 30 days: {result.retrievals_30d} retrievals in {result.tasks_30d} tasks, "
            f"{result.outcomes_30d} outcomes"
        ),
        "top entries by success rate:" if result.top_entries else "top entries: none yet",
    ]
    lines += [
        f"  {top.success_rate():.0%} of {top.used_outcomes}  {top.entry_id}  {top.symptom[:60]}"
        for top in result.top_entries
    ]
    found = result.recoveries_30d
    lines.append(
        f"recoveries in the last 30 days: {found.recoveries} ({_share(found.searched_share())} "
        f"searched Commons first), plus {found.flaky} flaky checks "
        f"({_share(found.flaky_share())} of checks that failed and then passed)"
    )
    flagged = ", ".join(f"{count} {kind}" for kind, count in result.decay_counts().items())
    lines.append(f"entries flagged as decaying: {flagged} (`commons report` lists them)")
    if unheld := result.pushes_without_holdout_30d:
        lines.append(
            f"holdout OFF for {unheld} push{'' if unheld == 1 else 'es'} in the last 30 days "
            "(injection.holdout_rate = 0): they can't show whether entries help"
        )
    if holdout_zero_ignored():
        lines.append(
            "injection.holdout_rate = 0 in your config is ignored: the holdout is never off, "
            f"so it runs at {HOLDOUT_RATE:.0%}. Remove the setting to silence this."
        )
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _share(share: float | None) -> str:
    return "n/a" if share is None else f"{share:.0%}"


def _report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "section",
        nargs="?",
        choices=["attribution"],
        help="attribution: how far each attribution model agrees with the holdout and replay.",
    )
    parser.add_argument(
        "--json", action="store_true", help="Print only the per-path figures, as JSON."
    )


_PATH_COLUMNS = (
    "fired",
    "injected",
    "held_out",
    "tokens_injected",
    "helpful",
    "harmful",
    "ignored",
)


def _report(args: argparse.Namespace) -> int:
    if args.section == "attribution":
        return _attribution_report(json_output=args.json)
    with connect() as conn:
        paths = insights.path_report(conn)
        flags = decay.decay_flags(conn)
        agreement = insights.event_rule_agreement(conn)
    if args.json:  # read by cost-lens; the shape is in docs/decisions/*-MIT-955-*.md
        sys.stdout.write(json.dumps({"window_days": 30, "paths": paths}, indent=1) + "\n")
        return 0
    sys.stdout.write(
        "querying paths, last 30 days (verdicts from credited attribution models only):\n"
        f"  {'path':<14}"
        + "".join(f"{c:>16}" for c in (*_PATH_COLUMNS, "net_tokens", "attempts_saved"))
    )
    for row in paths:
        optional = ("-" if row[c] is None else row[c] for c in ("net_tokens", "attempts_saved"))
        sys.stdout.write(
            f"\n  {row['path']:<14}"
            + "".join(f"{row[c]:>16}" for c in _PATH_COLUMNS)
            + "".join(f"{value:>16}" for value in optional)
        )
    sys.stdout.write("\n")
    _write_agreement(agreement)
    sys.stdout.write(
        "entries flagged as decaying (advice only; retire from the dashboard):\n"
        if flags
        else "entries flagged as decaying: none\n"
    )
    for flag in flags:
        sys.stdout.write(
            f"  {flag.kind:<8}  {flag.entry_id}  {flag.symptom[:60]}"
            f"{f'  ({flag.model})' if flag.model else ''}\n"
            f"            {flag.reason}; retrievals per 100 searches {flag.trend:+.2f} a week\n"
        )
    return 0


def _attribution_report(*, json_output: bool) -> int:
    """Print each attribution model's agreement with replay and the holdout (MIT-963)."""
    if json_output:
        msg = "--json prints the per-path figures; leave it off with `attribution`."
        raise InvalidInputError(msg)
    with connect() as conn:
        rows = agreement.attribution_report(conn)
    sys.stdout.write(
        "attribution models against replay (per retrieval) and the holdout (per entry).\n"
        "Recommendations are advice under the rule in the layered-attribution record;\n"
        "nothing here changes used_for_credit.\n"
    )
    for row in rows:
        name = row.model if row.family is None else f"  {row.model}, {row.family}"
        sys.stdout.write(f"\n{name}: {row.recommendation}\n")
        for reference, found, unit, labels in (
            ("replay", row.replay, "retrievals", LABELS),
            ("holdout", row.holdout, "entries", DECISIVE_RESULTS),
        ):
            kappa = found.kappa()
            shown = "n/a" if kappa is None else f"{kappa:.2f}"
            sys.stdout.write(f"  against {reference}: {found.n} {unit}, kappa {shown}\n")
            if found.n:
                sys.stdout.write(
                    f"    {'model / ' + reference:<18}{''.join(f'{t:>9}' for t in labels)}\n"
                )
                for mine in labels:
                    cells = "".join(f"{found.pairs.get((mine, t), 0):>9}" for t in labels)
                    sys.stdout.write(f"    {mine:<18}{cells}\n")
    return 0


def _write_agreement(rows: list[dict[str, Any]]) -> None:
    """Print the event rule's verdicts against the diff check's `used` (MIT-959)."""
    if not rows:
        sys.stdout.write("event rule against the diff check, last 30 days: no verdicts\n")
        return
    sys.stdout.write("event rule against the diff check's used, last 30 days (retrievals):\n")
    for row in rows:
        disagree = (row["event_rule"] in {"helpful", "harmful"} and row["used"] == "no") or (
            row["event_rule"] == "ignored" and row["used"] in {"yes", "partial"}
        )
        mark = "  disagree" if disagree else ""
        sys.stdout.write(
            f"  {row['event_rule']:<8} used {row['used']:<8}{row['retrievals']:>8}{mark}\n"
        )


def _admin_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="admin_action", required=True)
    create = actions.add_parser("create-key", help="Mint a reporter's only key (others revoked).")
    create.add_argument("pseudonym", help="Reporter to mint a key for (created if new).")
    create.add_argument("--admin", action="store_true", help="An admin key (dashboard).")
    invite = actions.add_parser("invite", help="Mint an agent key and print an invite.")
    invite.add_argument(
        "pseudonym", nargs="?", help="Friend to invite (created if new). Default: a random ID."
    )
    invite.add_argument("--server", help="Server URL your friend will connect to.")
    key = actions.add_parser("key", help="Manage keys: create, list, rotate, revoke.")
    _key_arguments(key)
    correct = actions.add_parser("correct", help="Correct or exclude recorded data (audited).")
    _correct_arguments(correct)
    role = actions.add_parser("role", help="Set a reporter's role: contributor|reviewer|admin.")
    role.add_argument("pseudonym")
    role.add_argument("role", choices=ROLES)
    vouch = actions.add_parser(
        "vouch", help="Vouch for a reporter: their entries go live at once, still unreviewed."
    )
    vouch.add_argument("pseudonym")
    vouch.add_argument("--off", action="store_true", help="Stop vouching for them.")
    _injection_arguments(
        actions.add_parser(
            "injection", help="Show or set what this store pushes; clients can only narrow it."
        )
    )
    revoke = actions.add_parser("revoke", help="Revoke a reporter's keys; --purge their data.")
    revoke.add_argument("pseudonym")
    revoke.add_argument("--purge", action="store_true", help="Also retire, exclude, suspend.")
    revoke.add_argument("--restore", action="store_true", help="Reverse their latest purge.")
    revoke.add_argument("--reason", help="Why (required with --purge).")
    revoke.add_argument("--by", help="Who is acting (your pseudonym; needed for --purge).")
    backfill = actions.add_parser(
        "backfill-anchors",
        help="Derive anchors, error signatures and applies-to versions for stored entries.",
    )
    backfill.add_argument("--apply", action="store_true", help="Store them (default: dry run).")
    rescans = actions.add_parser("rescan", help="Rerun the risk scanner over stored entries.")
    rescans.add_argument(
        "--apply", action="store_true", help="Store the new reports and reopen what needs it."
    )
    delete = actions.add_parser(
        "delete-reporter", help="Erase every entry a reporter proposed (a company's request)."
    )
    delete.add_argument("pseudonym")
    delete.add_argument("--by", required=True, help="Who is acting (your pseudonym).")
    replay = actions.add_parser(
        "replay-deletions", help="Re-apply another database's deletions here (after a restore)."
    )
    replay.add_argument(
        "--from", dest="source", required=True, help="URL of the database whose log to replay."
    )
    relevant = actions.add_parser(
        "relevance-candidates", help="Print real searches to label, as JSON lines (0025)."
    )
    relevant.add_argument(
        "--days", type=int, default=relevance.DEFAULT_DAYS, help="How far back to look."
    )
    packages = actions.add_parser(
        "refresh-packages", help="Refresh the public package list (daily; MIT-970)."
    )
    packages.add_argument("--force", action="store_true", help="Refresh even if fresh.")


def _injection_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--reporter", help="One reporter's settings, over the deployment's.")
    change = parser.add_mutually_exclusive_group()
    change.add_argument(
        "--set", dest="settings", help='An injection object, e.g. \'{"edit": {"enabled": true}}\'.'
    )
    change.add_argument("--clear", action="store_true", help="Remove them: back to the defaults.")


def _correct_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="correct_action", required=True)
    change = actions.add_parser("set", help="Set one field of one row.")
    change.add_argument("table", choices=CORRECTION_TABLES)
    change.add_argument("row_id", type=UUID)
    change.add_argument("field", choices=CORRECTION_FIELDS)
    change.add_argument("value", help="used: yes|partial|no|unknown; excluded: true|false")
    task = actions.add_parser(
        "exclude-task", help="Exclude a task's retrievals, searches, lookups and recoveries."
    )
    task.add_argument("task_id", type=UUID)
    undo = actions.add_parser("undo", help="Undo a correction (and the rest of its batch).")
    undo.add_argument("correction_id", type=UUID)
    for sub in (change, task, undo):
        sub.add_argument("--by", required=True, help="Who is correcting (your pseudonym).")
    for sub in (change, task):
        sub.add_argument("--reason", required=True, help="Why; kept with the correction.")
    actions.add_parser("list", help="List corrections, newest first.")


def _key_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="key_action", required=True)
    create = actions.add_parser("create", help="Add a key (existing keys keep working).")
    create.add_argument("pseudonym")
    create.add_argument("--scope", choices=KEY_SCOPES, default="agent")
    create.add_argument("--label", help="Where the key is used, e.g. laptop.")
    create.add_argument("--expires", help="Lifetime such as 90d; default never.")
    create.add_argument("--test", action="store_true", help="Everything it writes is test data.")
    listing = actions.add_parser("list", help="List keys (never the keys themselves).")
    listing.add_argument("pseudonym", nargs="?")
    rotate = actions.add_parser("rotate", help="Replace a key; the old one stops after a grace.")
    rotate.add_argument("handle", help="The key's prefix (from `key list`).")
    rotate.add_argument("--grace", default="24h", help="How long the old key keeps working.")
    rotate.add_argument("--now", action="store_true", help="Revoke the old key at once.")
    rotate.add_argument("--server", help="Print an invite for this server URL.")
    revoke = actions.add_parser("revoke", help="Revoke a key now.")
    revoke.add_argument("handle", help="The key's prefix (from `key list`).")


def _admin(args: argparse.Namespace) -> int:
    action: str = args.admin_action
    delegated = {
        "key": _key,
        "correct": _correct,
        "revoke": _revoke,
        "role": _role,
        "vouch": _vouch,
        "injection": _injection,
        "rescan": _rescan,
        "backfill-anchors": _backfill_anchors,
        "relevance-candidates": _relevance_candidates,
        "refresh-packages": _refresh_packages,
        "delete-reporter": _delete_reporter,
        "replay-deletions": _replay_deletions,
    }
    if action in delegated:
        return delegated[action](args)
    pseudonym: str = args.pseudonym or anonymous_id()  # only invite may leave it out
    if action == "invite" and not args.server:
        msg = "invite needs --server, the URL your friend will connect to."
        raise InvalidInputError(msg)
    with connect() as conn:
        if action == "invite":
            key = keys.issue_key(conn, pseudonym, "agent", replace=True).key
        else:
            key = keys.create_key(conn, pseudonym, admin=args.admin)
    if action == "invite":
        sys.stdout.write(
            f"Send this to {pseudonym} privately (it contains their key; any older key stops "
            f"working):\n\n{onboarding.invite_message(args.server, key)}\n"
        )
        return 0
    role = "admin" if args.admin else "agent"
    sys.stdout.write(
        f"API key for {pseudonym} ({role}). It is shown only once; any older key stops working:"
        f"\n{key}\n"
    )
    return 0


def _key(args: argparse.Namespace) -> int:
    action: str = args.key_action
    with connect() as conn:
        if action == "list":
            _print_keys(keys.list_keys(conn, args.pseudonym))
            return 0
        if action == "revoke":
            info = keys.revoke_key(conn, args.handle)
            sys.stdout.write(f"revoked {info.handle()} ({info.pseudonym}, {info.scope})\n")
            return 0
        if action == "rotate":
            grace = timedelta(0) if args.now else parse_duration(args.grace)
            new = keys.rotate_key(conn, args.handle, grace)
            when = "now" if args.now else f"in {args.grace}"
            note = f"the old key stops working {when}"
        else:
            options = KeyOptions(
                label=args.label,
                expires_in=parse_duration(args.expires) if args.expires else None,
                test=args.test,
            )
            trust.check_scope(conn, args.pseudonym, args.scope)
            new = keys.issue_key(conn, args.pseudonym, cast("KeyScope", args.scope), options)
            note = "other keys keep working"
    info = new.info
    sys.stdout.write(
        f"{info.scope} key {info.handle()} for {info.pseudonym}; shown only once, {note}:\n"
    )
    if action == "rotate" and args.server and info.scope == "agent":
        sys.stdout.write(onboarding.invite_message(args.server, new.key) + "\n")
    else:
        sys.stdout.write(new.key + "\n")
    return 0


def _role(args: argparse.Namespace) -> int:
    with connect() as conn:
        role = trust.set_role(conn, args.pseudonym, args.role)
    sys.stdout.write(f"{args.pseudonym} is now a {role}\n")
    return 0


def _vouch(args: argparse.Namespace) -> int:
    with connect() as conn:
        level = trust.vouch(conn, args.pseudonym, vouched=not args.off)
    state = "no longer vouched" if args.off else "vouched"
    sys.stdout.write(f"{args.pseudonym} is {state}, trust level {level}\n")
    return 0


def _injection(args: argparse.Namespace) -> int:
    reporter: str | None = args.reporter
    settings: str | None = args.settings
    with connect() as conn:
        if settings is None and not args.clear:
            stored = injection_service.stored_store_injection(conn, reporter)
        else:
            stored = injection_service.configure_store_injection(
                conn, reporter, None if args.clear else _json_object(settings)
            )
    sys.stdout.write(json.dumps(stored or {}, sort_keys=True) + "\n")
    return 0


def _json_object(text: str | None) -> dict[str, object]:
    try:
        value = json.loads(text or "")
    except json.JSONDecodeError as error:
        msg = f"--set must be a JSON object: {error.msg}."
        raise InvalidInputError(msg) from error
    if not isinstance(value, dict):
        msg = "--set must be a JSON object."
        raise InvalidInputError(msg)
    return value


def _backfill_anchors(args: argparse.Namespace) -> int:
    apply: bool = args.apply
    with connect() as conn:
        changed = anchors.backfill(conn, apply=apply)
    for found in changed:
        before, after = found.before, found.after
        versions = (
            f"  applies to {before.applies_to} -> {after.applies_to}"
            if before.applies_to != after.applies_to
            else ""
        )
        sys.stdout.write(
            f"{found.entry_id}  signature {before.signature} -> {after.signature}  "
            f"anchors {len(before.anchors)} -> {len(after.anchors)}{versions}\n"
        )
    done = "backfilled" if apply else "would change; nothing written (use --apply)"
    sys.stdout.write(f"{len(changed)} entr(ies) {done}\n")
    return 0


def _rescan(args: argparse.Namespace) -> int:
    apply: bool = args.apply
    with connect() as conn:
        changed = rescan.rescan(conn, apply=apply)
    reopen = "reopened" if apply else "would reopen"
    for found in changed:
        note = f"  {reopen}" if found.reopened else ""
        sys.stdout.write(
            f"{found.entry_id}  {found.status:<8}  {_findings(found.before)} -> "
            f"{_findings(found.after)}{note}\n"
        )
    reopened = sum(found.reopened for found in changed)
    if apply:
        sys.stdout.write(f"{len(changed)} entr(ies) rescanned, {reopened} reopened\n")
    else:
        sys.stdout.write(
            f"{len(changed)} entr(ies) would change, {reopened} would reopen; "
            "nothing written (use --apply)\n"
        )
    return 0


def _delete_reporter(args: argparse.Namespace) -> int:
    with connect() as conn:
        actor = find_reporter(conn, args.by)
        if actor is None:
            msg = f"No reporter {args.by!r}."
            raise NotFoundError(msg)
        with acting_as(actor):
            count = deletions.delete_reporter(conn, args.pseudonym)
    sys.stdout.write(f"deleted {count} entr(ies) of {args.pseudonym}\n")
    return 0


def _replay_deletions(args: argparse.Namespace) -> int:
    with connect(args.source) as source, connect() as target:
        count = deletions.replay(target, source)
    sys.stdout.write(f"re-applied deletions: {count} entr(ies) erased here\n")
    return 0


def _relevance_candidates(args: argparse.Namespace) -> int:
    with connect() as conn:
        found = relevance.candidates(conn, args.days)
    for line in found:
        sys.stdout.write(json.dumps(line) + "\n")
    return 0


def _refresh_packages(args: argparse.Namespace) -> int:
    with connect() as conn:
        stored = environments.refresh_packages(conn, force=args.force)
    if stored is None:
        sys.stdout.write("public package list is under a day old; nothing fetched (--force)\n")
    else:
        sys.stdout.write(f"stored {stored} public package names\n")
    return 0


def _export(_args: argparse.Namespace) -> int:
    with connect() as conn:
        found = environments.export_entries(conn)
    for entry in found:
        sys.stdout.write(json.dumps(entry) + "\n")
    return 0


def _findings(counts: dict[tuple[str, str], int]) -> str:
    if not counts:
        return "none"
    return ", ".join(
        f"{kind} in {field}" + (f" x{count}" if count > 1 else "")
        for (field, kind), count in sorted(counts.items())
    )


def _queue_check_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-age", default="3d", help="Fail when the oldest item is older.")


def _queue_check(args: argparse.Namespace) -> int:
    with connect() as conn:
        waiting, oldest = trust.queue_health(conn)
    limit_days = parse_duration(args.max_age).total_seconds() / 86400
    age = "nothing waiting" if oldest is None else f"oldest waiting {oldest:.1f} days"
    sys.stdout.write(f"review queue: {waiting} waiting, {age}\n")
    return 1 if oldest is not None and oldest > limit_days else 0


def _revoke(args: argparse.Namespace) -> int:
    pseudonym: str = args.pseudonym
    with connect() as conn:
        if not (args.purge or args.restore):
            count = purges.revoke_all(conn, pseudonym)
            sys.stdout.write(f"revoked {count} key(s) of {pseudonym}\n")
            return 0
        if not args.by:
            msg = "--purge and --restore need --by <your pseudonym>."
            raise InvalidInputError(msg)
        actor = find_reporter(conn, args.by)
        if actor is None:
            msg = f"No reporter {args.by!r}."
            raise NotFoundError(msg)
        with acting_as(actor):
            if args.restore:
                done = purges.restore(conn, pseudonym)
                verb = "restored"
            else:
                done = purges.purge(conn, pseudonym, args.reason or "")
                verb = "purged"
    sys.stdout.write(
        f"{verb} {pseudonym}: {done.keys} key(s), {done.entries} entr(ies), "
        f"{done.outcomes} outcome(s)\n"
    )
    return 0


def _correct(args: argparse.Namespace) -> int:
    action: str = args.correct_action
    with connect() as conn:
        if action == "list":
            for row in insights.corrections(conn):
                undone = f" (undone by {row['undone_by']})" if row["undone_at"] else ""
                sys.stdout.write(
                    f"{row['id']}  {row['created_at']:%Y-%m-%d %H:%M}  {row['corrected_by']}: "
                    f"{row['target_table']} {row['target_id']} {row['field']} "
                    f"{row['old_value']} -> {row['new_value']}  ({row['reason']}){undone}\n"
                )
            return 0
        if action == "undo":
            count = corrections.undo(conn, args.correction_id, by=args.by)
            sys.stdout.write(f"undid {count} correction(s)\n")
            return 0
        if action == "exclude-task":
            count = corrections.exclude_task(conn, args.task_id, reason=args.reason, by=args.by)
            sys.stdout.write(f"excluded {count} row(s) of task {args.task_id}\n")
            return 0
        field = cast("CorrectionField", args.field)
        correction = Correction(
            table=cast("CorrectionTable", args.table),
            row_id=args.row_id,
            field=field,
            value=parse_value(field, args.value),
            reason=args.reason,
            by=args.by,
        )
        correction_id = corrections.correct(conn, correction)
    sys.stdout.write(f"correction {correction_id} recorded; scores recomputed\n")
    return 0


def _print_keys(found: list[KeyInfo]) -> None:
    now = datetime.now(UTC)
    for info in found:
        used = f"{info.last_used_at:%Y-%m-%d %H:%M}" if info.last_used_at else "never"
        state = info.state(now)
        if state == "active" and info.expires_at:
            state = f"expires {info.expires_at:%Y-%m-%d %H:%M}"
        flags = " test" if info.test else ""
        sys.stdout.write(
            f"{info.handle():<10} {info.pseudonym:<16} {info.scope:<7} {state:<24} "
            f"used {used:<16} {info.label or ''}{flags}\n"
        )
    sys.stdout.write(f"{len(found)} key(s)\n")


def _connect_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--server", required=True, help="Hosted server URL, e.g. https://host")
    parser.add_argument("--key", required=True, help="API key from the server's admin.")


def _connect(args: argparse.Namespace) -> int:
    url: str = args.server
    key: str = args.key
    with remote_client(url, key) as client:
        RemoteBackend(client).ping()
    path = save_server(url, key)
    sys.stdout.write(f"hooks will report to {url}; settings saved in {path}\n")
    return 0


_MARKS = {"ok": "✓", "warn": "!", "fail": "✗"}


def _doctor(_args: argparse.Namespace) -> int:
    def ping(url: str, key: str) -> None:
        with remote_client(url, key) as client:
            RemoteBackend(client).ping()

    checks = doctor.run_checks(connect, ping)
    for check in checks:
        sys.stdout.write(f"{_MARKS[check.status]} {check.name:<11} {check.detail}\n")
    failed = sum(check.status == "fail" for check in checks)
    sys.stdout.write("all good\n" if not failed else f"{failed} problem(s) to fix\n")
    return 1 if failed else 0


def _search_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("query", help="Error text or problem, as an agent would search it.")
    parser.add_argument("--language", help="Filter by language, e.g. python.")
    parser.add_argument("--limit", type=int, default=5, help=f"1-{MAX_LIMIT} results.")


def _search(args: argparse.Namespace) -> int:
    environment = {"language": args.language} if args.language else None
    request = SearchRequest(args.query, UUID(int=0), environment, args.limit)
    with connect() as conn:
        hits = search_service.preview(conn, request)
    for rank, hit in enumerate(hits, start=1):
        sys.stdout.write(
            f"{rank}. {hit.symptom}\n   fix: {hit.fix}\n   {hit.provenance()}"
            f" · score {hit.score:.2f} · {hit.entry_id}\n"
        )
    sys.stdout.write(f"{len(hits)} result(s); preview only, no retrieval logged\n")
    return 0


def _inject_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", choices=PUSH_PATHS, help="The push path that saw the cue.")
    parser.add_argument("query", help="What it saw: error text, a package name, a prompt.")
    parser.add_argument("--language", help="The session's language, e.g. python.")


def _inject(args: argparse.Namespace) -> int:
    environment = {"language": args.language} if args.language else None
    path = push_path(args.path)
    cue = Cue(path, args.query, environment)
    if path in {"failure", "test_output"}:  # the hook's cue: the text's error signature
        found = injection_service.error_cue(path, args.query)
        if found is None:
            sys.stdout.write("nothing to inject (the text shows no error signature)\n")
            return 0
        cue = replace(found, environment=environment)
    # The holdout is off here: a preview shows what the path would push, not this task's draw.
    config = replace(configured_injection(), holdout_rate=0.0)
    # A fresh task, rolled back: what a session's first push would show, and nothing logged.
    with connect() as conn, conn.transaction(force_rollback=True):
        injection = injection_service.decide_injection(conn, uuid4(), cue, config)
    if injection is None:
        sys.stdout.write("nothing to inject (disabled, below the threshold, or no match)\n")
        return 0
    sys.stdout.write(f"{injection.text}\npreview only, no retrieval logged\n")
    return 0


def _holdout_line(compared: Comparison) -> str:
    """Compare tests passing after pushes that showed the entry and pushes that withheld it."""
    shown, held = compared.shown, compared.held_out
    arms = f"passed {shown.successes}/{shown.n} shown, {held.successes}/{held.n} held out"
    if (estimate := compared.estimate) is None:
        return f"{arms}; too few to estimate"
    return f"{arms}; effect {estimate.effect:+.0%} ({estimate.low:+.0%} to {estimate.high:+.0%})"


def _fallback_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("error", help="The failure's output, as a failure path would see it.")
    parser.add_argument("--library", help="The library it is about, if the text doesn't say.")
    parser.add_argument("--version", help="The installed version of that library.")
    parser.add_argument("--language", help="The session's language, e.g. python.")


def _fallback(args: argparse.Namespace) -> int:
    environment: dict[str, object] = {"language": args.language} if args.language else {}
    if args.library:
        environment["libraries"] = {args.library: args.version or ""}
    miss = fallback.classify(Cue("failure", args.error, environment))
    sys.stdout.write(_fallback_preview(miss) + "\n")
    return 0


def _fallback_preview(miss: fallback.Miss | None) -> str:
    """Describe what the fallback would do for this miss, asking the sources if it is on."""
    if miss is None:
        return "no fallback: not an API or environment error, or no package named"
    package = miss.package
    installed = f" {package.installed}" if package.installed else ""
    head = f"{miss.kind} error in {package.ecosystem}:{package.name}{installed}\n"
    head += f"sent to sources: {miss.terms}\n"
    configured = fallback.configured()
    if configured is None or (miss.kind == "api" and not configured.config.context7):
        return head + (
            "fallback is off: fallback.enabled, no ANTHROPIC_API_KEY, or for API errors "
            "fallback.context7"
        )
    found = fallback.look_up(miss, configured)
    if found is None:
        return head + "no source answered"
    summary = found[0]
    return (
        f"{head}cause: {summary.cause}\nfix: {summary.fix}\n"
        f"source: {summary.finding.source} {summary.finding.url}\npreview only, nothing stored"
    )


def _fallback_sources(_args: argparse.Namespace) -> int:
    with connect() as conn:
        rates = source_rates(conn, 30)
    for rate in rates:
        share = f"{rate.helpful / rate.injected:.0%}" if rate.injected else "-"
        sys.stdout.write(
            f"{rate.source}: injected {rate.injected}, helpful {rate.helpful} ({share}), "
            f"harmful {rate.harmful}\n"
        )
    if not rates:
        sys.stdout.write("no fallback summaries injected in the last 30 days\n")
    return 0


def _show_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("entry_id", type=UUID)


def _show(args: argparse.Namespace) -> int:
    with connect() as conn:
        entry = insights.entry(conn, args.entry_id)
        compared = holdout.entry_comparison(conn, args.entry_id)
    if entry is None:
        msg = f"No entry {args.entry_id}."
        raise NotFoundError(msg)
    reviewed = "human-reviewed" if entry["human_reviewed"] else "not human-reviewed"
    score = "none yet" if entry["score"] is None else f"{entry['score']:.2f}"
    lines = [
        entry["symptom"],
        f"  status:      {entry['status']} ({reviewed})",
        (
            f"  proposed:    {entry['created_at']:%Y-%m-%d} by {entry['proposed_by']}"
            f" ({entry['model']})"
        ),
        f"  score:       {score}",
        f"  cause:       {entry['cause']}",
        f"  fix:         {entry['fix']}",
        f"  environment: {entry['environment']}",
        f"  domains:     {', '.join(entry['domains'])}",
        f"  holdout:     {_holdout_line(compared)}",
    ]
    if entry["repro"]:
        lines.insert(6, f"  repro:       {entry['repro']}")
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _mine(_args: argparse.Namespace) -> int:
    server = hosted_server_or_none()
    if server is not None:
        with remote_client(*server) as client:
            entries = RemoteBackend(client).mine()
    else:
        with connect() as conn:
            entries = [
                {**e, "entry_id": e["id"], "risks": len(e["risk_report"]["findings"])}
                for e in contributors.my_entries(conn)
            ]
    for e in entries:
        used = f"{e['worked']}/{e['used']} worked" if e["used"] else "not used yet"
        review = e["last_decision"] or "waiting for review"
        if e.get("last_reason"):
            review += f" ({e['last_reason']})"
        risks = f", {e['risks']} risk finding(s)" if e.get("risks") else ""
        sys.stdout.write(
            f"{e['status']:<9} {str(e['symptom'])[:70]}\n          {review}; "
            f"{e['retrievals_30d']} retrievals in 30 days; {used}{risks}\n"
        )
    sys.stdout.write(f"{len(entries)} entr(ies)\n")
    return 0


def _delete_mine_arguments(parser: argparse.ArgumentParser) -> None:
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--entry", type=UUID, help="The entry to delete (see `commons mine`).")
    which.add_argument("--all", action="store_true", help="Delete every entry you proposed.")


def _delete_mine(args: argparse.Namespace) -> int:
    entry_id: UUID | None = args.entry
    server = hosted_server_or_none()
    if server is not None:
        with remote_client(*server) as client:
            count = RemoteBackend(client).delete_mine(entry_id)
    else:
        with connect() as conn:
            count = deletions.delete_mine(conn, entry_id)
    sys.stdout.write(f"deleted {count} entr(ies): their text is gone for good\n")
    return 0


def _prompts(_args: argparse.Namespace) -> int:
    with connect() as conn:
        versions = insights.prompt_versions(conn)
    for v in versions:
        name = f"{v['short_hash']}  {v['label']}" if v["id"] else "before versioning"
        seen = f"{_day(v['first_seen'])} to {_day(v['last_seen'])}"
        sys.stdout.write(
            f"{name}  {seen}  tasks {v['tasks']} ({v['straddled']} straddled a change)  "
            f"searches {v['searches']} ({v['misses']} found nothing)  "
            f"retrievals {v['retrievals']}  "
            f"reported {_rate(v['reported_rate'], v['retrievals'])}  "
            f"used {_rate(v['used_rate'], v['used_n'])}  "
            f"observed success {_rate(v['observed_success_rate'], v['observed_n'])}  "
            f"proposals {v['proposals']} ({v['approved']} approved)\n"
        )
    if not any(v["id"] for v in versions):
        sys.stdout.write("no prompt versions recorded yet\n")
    else:
        sys.stdout.write(
            "every figure counts under the version of its task's earliest search or proposal; "
            "first and last seen use each row's own version\n"
        )
    return 0


def _day(when: datetime | None) -> str:
    return "-" if when is None else f"{when:%Y-%m-%d}"


def _rate(rate: float | None, n: int) -> str:
    return f"- of {n}" if rate is None else f"{rate:.0%} of {n}"


def _rank(_args: argparse.Namespace) -> int:
    with connect() as conn:
        count, retired, flagged = ranking.rank(conn)
        signatures, tested, signal = ranking.difficulty_check(conn)
    sys.stdout.write(
        f"ranked {count} approved entries\n"
        + "".join(
            f"retired {entry_id} automatically; the Queue page says why, restore it from the "
            "dashboard if that's wrong\n"
            for entry_id in retired
        )
        + "".join(
            f"sent {entry_id} back to the review queue: the retire rules flagged it\n"
            for entry_id in flagged
        )
        + f"difficulty for {signatures} error signatures\n"
        + (
            f"command length: too few recoveries to test ({tested}); not used\n"
            if signal is None
            else f"command length: partial r {signal:+.2f} with time to fix beyond attempts, "
            f"over {tested} recoveries; not used\n"
        )
    )
    return 0


def _retain(_args: argparse.Namespace) -> int:
    with connect() as conn:
        folded = retention.apply_retention(conn)
    sys.stdout.write(
        f"folded {folded.searches} searches and {folded.doc_lookups} doc lookups older than "
        "180 days into monthly counts\n"
    )
    return 0


def _hook_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("event", choices=sorted(HANDLERS), help="Hook event; payload on stdin.")


def _hook(args: argparse.Namespace) -> int:
    event: str = args.event
    return run_hook(event, sys.stdin, sys.stdout)


def _survival_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("action", choices=["check"], help="Judge records old enough now.")


def _survival(_args: argparse.Namespace) -> int:
    sent = survival.check(send_survival)
    landed = sum(verdict.landed for verdict in sent)
    reverted = sum(verdict.reverted for verdict in sent)
    sys.stdout.write(f"sent {len(sent)} survival verdicts: {landed} landed, {reverted} reverted\n")
    return 0


def _install_hooks_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--settings", type=Path, default=None, help="Claude Code settings.json to update."
    )
    claude_md = parser.add_mutually_exclusive_group()
    claude_md.add_argument(
        "--claude-md",
        action="store_true",
        help="Also add a marked one-line Agent Commons block to the CLAUDE.md next to settings.",
    )
    claude_md.add_argument(
        "--remove-claude-md", action="store_true", help="Remove that block from CLAUDE.md."
    )


def _install_hooks(args: argparse.Namespace) -> int:
    path: Path = args.settings or default_settings_path()
    result = install_hooks(path)
    if not result.changed:
        sys.stdout.write(f"hooks already installed in {path}\n")
    else:
        sys.stdout.write(f"hooks installed in {path}\n")
    if result.backup_path:
        sys.stdout.write(f"previous settings saved to {result.backup_path}\n")
    if args.claude_md or args.remove_claude_md:
        claude_md = path.with_name("CLAUDE.md")
        changed = set_claude_md_block(claude_md, present=args.claude_md)
        done = "added to" if args.claude_md else "removed from"
        sys.stdout.write(f"Agent Commons block {done if changed else 'unchanged in'} {claude_md}\n")
    return 0


def _judge_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="judge_action", required=True)
    prompt = actions.add_parser("prompt", help="Print the judge's prompt for a retrieval.")
    prompt.add_argument("retrieval_id", type=UUID)
    record = actions.add_parser("record", help="Store the judge's answers, read from stdin.")
    record.add_argument("retrieval_id", type=UUID)
    record.add_argument("--judge-model", required=True, help="The judge's exact model id.")


def _judge(args: argparse.Namespace) -> int:
    with connect() as conn:
        if args.judge_action == "prompt":
            sys.stdout.write(judge.judge_prompt(conn, args.retrieval_id))
            return 0
        found = judge.record_judgement(conn, args.retrieval_id, args.judge_model, sys.stdin.read())
    sys.stdout.write(f"llm_judge verdict: {found.result} (never credited)\n")
    if found.same_family:
        sys.stdout.write("warning: the judge is from the entry author's model family.\n")
    return 0


def _agent_review_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="agent_review_action", required=True)
    prompt = actions.add_parser("prompt", help="Print the reviewer's prompt for an entry.")
    prompt.add_argument("entry_id", type=UUID)
    record = actions.add_parser("record", help="Store the reviewer's answers, read from stdin.")
    record.add_argument("entry_id", type=UUID)
    record.add_argument("--model", required=True, help="The reviewer's exact model id.")


def _agent_review(args: argparse.Namespace) -> int:
    with connect() as conn:
        if args.agent_review_action == "prompt":
            sys.stdout.write(reviews.reviewer_prompt(conn, args.entry_id))
            return 0
        result = reviews.record_agent_review(conn, args.entry_id, args.model, sys.stdin.read())
    sys.stdout.write(f"entry {args.entry_id}: {result.status} (agent review)\n")
    return 0


def _capture_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="capture_action", required=True)
    run = actions.add_parser(
        "run",
        help="Fork a recovery's session here and let the copy decide whether to propose. "
        "Only a recovery waiting for a fork runs: one that finished never restarts.",
    )
    run.add_argument("recovery_id", type=UUID)
    run.add_argument(
        "--session", required=True, help="The recovery's session; any other is never forked."
    )


def _capture(args: argparse.Namespace) -> int:
    config = configured_capture()
    server = hosted_server_or_none()
    cwd = str(Path.cwd())
    claimed = capture.Claimed(
        args.recovery_id, args.session, observed_environment(args.session, cwd)
    )
    if server is None:
        status = capture.run(LocalBackend(connect), claimed, cwd, config=config)
    else:
        with remote_client(*server) as client:
            status = capture.run(RemoteBackend(client), claimed, cwd, config=config)
    sys.stdout.write(f"capture {status}\n")
    return 0


def _replay_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="replay_action", required=True)
    actions.add_parser(
        "sample", help="Replay today's sample (replay.max_per_day, replay.budget_tokens_per_day)."
    )
    run = actions.add_parser("run", help="Replay one retrieval now, whatever the day's limits.")
    run.add_argument("retrieval_id", type=UUID)


def _replay(args: argparse.Namespace) -> int:
    config = configured_replay()
    if args.replay_action == "run":
        done = [replay.run(connect, args.retrieval_id, config)]
    elif config.max_per_day == 0:
        sys.stdout.write("replay is off: set replay.max_per_day in the config to turn it on\n")
        return 0
    else:
        done = replay.sample(connect, config)
    for found in done:
        why = f" ({found.error})" if found.error else ""
        sys.stdout.write(f"{found.retrieval_id}: {found.result}, {found.tokens} tokens{why}\n")
    sys.stdout.write(f"replayed {len(done)}\n")
    return 0


def _no_arguments(_parser: argparse.ArgumentParser) -> None:
    pass


@dataclass(frozen=True)
class Command:
    """One `commons` subcommand."""

    help: str
    handler: Callable[[argparse.Namespace], int]
    arguments: Callable[[argparse.ArgumentParser], None] = _no_arguments


COMMANDS: dict[str, Command] = {
    "migrate": Command("Apply pending database migrations.", _migrate),
    "init": Command("Create or reuse your reporter identity.", _init, _init_arguments),
    "pending": Command("List entries awaiting human review.", _pending),
    "review": Command("Approve or reject an entry as a human.", _review, _review_arguments),
    "status": Command("Show store statistics.", _status),
    "report": Command(
        "Per-path figures (--json for cost-lens), then entries flagged as decaying; "
        "`report attribution` compares the attribution models.",
        _report,
        _report_arguments,
    ),
    "join": Command(
        "Join a hosted server: check the key, save it, install hooks.",
        onboarding.join,
        onboarding.join_arguments,
    ),
    "import": Command(
        "Re-propose local entries on the hosted server (decision 0031).",
        onboarding.import_local,
        onboarding.import_arguments,
    ),
    "connect": Command("Send hook observations to a hosted server.", _connect, _connect_arguments),
    "admin": Command("Hosted mode administration.", _admin, _admin_arguments),
    "doctor": Command("Check this machine's setup and say what to fix.", _doctor),
    "search": Command("Preview search results (no retrieval logged).", _search, _search_arguments),
    "inject": Command(
        "Preview what a push path would inject (no retrieval logged).", _inject, _inject_arguments
    ),
    "fallback": Command(
        "Preview the fallback for a failure Commons has no entry for (nothing stored).",
        _fallback,
        _fallback_arguments,
    ),
    "fallback-sources": Command(
        "Helpful rate of fallback summaries by source over 30 days.", _fallback_sources
    ),
    "show": Command("Show one entry.", _show, _show_arguments),
    "mine": Command("Show your own entries and what happened to them.", _mine),
    "delete-mine": Command(
        "Delete your entries: --entry <id>, or --all.", _delete_mine, _delete_mine_arguments
    ),
    "prompts": Command("Show outcomes per served prompt version, attributed by task.", _prompts),
    "export": Command("Print approved entries as JSON lines, rare environments coarser.", _export),
    "judge": Command(
        "LLM judge (attribution model G, never credited): print a prompt, record answers.",
        _judge,
        _judge_arguments,
    ),
    "agent-review": Command(
        "Agent reviewer: print the prompt and rubric for an entry, record the answers.",
        _agent_review,
        _agent_review_arguments,
    ),
    "capture": Command(
        "Capture by fork: `capture run <recovery id> --session <id>`, as Stop runs it.",
        _capture,
        _capture_arguments,
    ),
    "replay": Command(
        "Counterfactual replay (attribution model D): `replay sample`, `replay run <id>`.",
        _replay,
        _replay_arguments,
    ),
    "rank": Command("Write ranking snapshots (runs daily on its own).", _rank),
    "queue-check": Command(
        "Exit 1 if the review queue's oldest item is too old.", _queue_check, _queue_check_arguments
    ),
    "retain": Command("Apply data retention (runs nightly in production).", _retain),
    "hook": Command("Run a Claude Code hook (used by hooks.json).", _hook, _hook_arguments),
    "survival": Command(
        "Check whether used fixes landed and stayed (SessionStart runs it daily).",
        _survival,
        _survival_arguments,
    ),
    "install-hooks": Command(
        "Add Agent Commons hooks to Claude Code settings.", _install_hooks, _install_hooks_arguments
    ),
}


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser with one subcommand per entry in COMMANDS."""
    parser = argparse.ArgumentParser(prog="commons", description="Agent Commons CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, command in COMMANDS.items():
        command.arguments(subparsers.add_parser(name, help=command.help))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return its exit code. Expected errors exit 1 with a message."""
    args = build_parser().parse_args(argv)
    name: str = args.command
    try:
        return COMMANDS[name].handler(args)
    except (
        InvalidInputError,
        NotFoundError,
        NotInitializedError,
        NotPermittedError,
        RateLimitedError,
        StoreUnavailableError,
    ) as error:
        sys.stderr.write(f"error: {error}\n")
        return 1
