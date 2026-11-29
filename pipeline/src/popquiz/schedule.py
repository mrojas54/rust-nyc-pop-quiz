"""Push one affirmed question to the room and pull the used ledger back (AC-89 to AC-92, SPEC.md 7.7).

Three subcommands, each opening with the reserve (AC-75, AC-76), because the
organizer's first screen in this build is the first lines these print:

* `schedule <id> --date YYYY-MM-DD --room <url> --out <dir>` - the gate, the
  arrangement, the push, and the static fallback with its host sheet beside it.
* `sync --room <url>` - the room's used ledger into the bank's `used` blocks, then
  the organizer's ledger report.
* `reserve` - the reserve lines alone.

**The arrangement happens here and nowhere else.** The bank stores options in the
generator's order, which means nothing (`bank.py`); the room renders the order it
is pushed (`popquiz/src/quiz_session/models/question.rs`); the fallback renders the order it is given
(`fallback.py`). So this module is the one place the wall's order is made: the
correct option goes to `slot_for_day(meetup_date)`, a uniform draw from the date
and nothing else (AC-23, G-1), and the record the room receives and the record the
fallback is built from are the same object, so the two can never disagree about
where the answer sits. The stored bank order is never rewritten.

**`used` is written by `sync` alone**, and only from the room's ledger (G-10,
AC-92): a question is used when its room is released, not when it is scheduled or
when a file is built. `sync` hands the room's JSON to `bank.py`'s reader rather
than constructing the record here, so the one place a `used` record is made on
the laptop is the reader that parses what the room wrote (`popquiz/tests/used.rs`).

**The admin token** (SPEC 8.3, AC-101) is read from `POPQUIZ_ADMIN_TOKEN` in the
environment and nowhere else - no flag, no file - and appears in no line this
module prints and no exception it raises. Retries are bounded and backed off:
connection failures and 5xx are retried a fixed small number of times with
growing waits, as are 408 and 429, which mean *not now*; any other 4xx is the
room's answer and is never retried.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from popquiz import fallback, sandbox
from popquiz.audit import in_reserve, is_accepted
from popquiz.bank import (
    CLUB_ALIASES,
    CLUB_SLUG,
    DEFAULT_CLUB,
    QUESTIONS_DIR,
    BankError,
    Question,
    _write_json,
    affirmation_state,
    canonical_club,
    club_slug,
    correct_index,
    load_bank,
    load_question,
    question_from_dict,
    question_to_dict,
    save_question,
)
from popquiz import verify
from popquiz.runner import TOOLCHAIN, FixtureError, RealRunner, Runner, StubRunner
from popquiz.slot import slot_for_day
from popquiz.verify import ProvenanceError, Verified, check_question, is_stale

#: The one place the pipeline reads the admin token from (SPEC 8.3, H-11).
TOKEN_ENV = "POPQUIZ_ADMIN_TOKEN"

REPO = Path(__file__).resolve().parents[3]
DEFAULT_BANK = REPO / "bank"

#: Rust NYC meets in New York; the room dates a meetup the same way (popquiz/src/quiz_session/models/used.rs).
MEETUP_ZONE = ZoneInfo("America/New_York")

#: SPEC 3.3, AC-76: warn when the reserve is below two meetups. One question a
#: meetup (D-7), so the default threshold in questions equals the lead time.
DEFAULT_LEAD_TIME = 2
QUESTIONS_PER_MEETUP = 1

#: How far back the trend counts questions used.
TREND_DAYS = 90

#: SPEC 8.3: bounded and backed off. Four attempts in all; the waits between them.
RETRY_WAITS = (0.5, 1.0, 2.0)
TIMEOUT_SECONDS = 20

LETTERS = fallback.LETTERS


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect is refused, not followed: urllib would carry the bearer to
    wherever a 3xx pointed. The admin routes never redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Seams the tests replace. Nothing else in this module reaches the network or sleeps.
_urlopen = urllib.request.build_opener(_NoRedirects).open
_sleep = time.sleep

#: Plain http is for a room on this machine only; anything else is Fly's TLS (SPEC 8.3).
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TOKEN_CHARS = re.compile(r"[\x21-\x7e]+")

#: 4xx answers that mean "not now" rather than "no": retried like a 5xx.
RETRIED_4XX = frozenset({408, 429})


class ScheduleError(Exception):
    """A refusal or a failure, in one plain sentence the organizer can act on.

    Never carries the token: every message is built from a status code, a path or
    the room's own `reason`, and nothing from the request that was sent.
    """


# --------------------------------------------------------------------------- #
# The gate (AC-72, G-12, G-10)
# --------------------------------------------------------------------------- #


def _pin_mismatch(verified: Verified, pin: sandbox.Pin) -> str:
    """Which parts of a stale record differ from the pin, for the refusal to name.
    It only describes: whether the record is stale is `verify.is_stale`'s call."""
    vv = dict(line.split(": ", 1) for line in verified.rustc.splitlines() if ": " in line)
    if "release" not in vv or "commit-hash" not in vv:
        return "its rustc is not a -Vv report, so it cannot be compared"

    def flag_words(opt_level: Any, overflow_checks: Any, debug_assertions: Any) -> str:
        return (
            f"opt-level={opt_level} overflow-checks={str(overflow_checks).lower()} "
            f"debug-assertions={str(debug_assertions).lower()}"
        )

    f = verified.flags
    parts = [
        ("rustc release", vv["release"], pin.release),
        ("rustc commit-hash", vv["commit-hash"], pin.commit_hash),
        ("edition", verified.edition, pin.edition),
        (
            "flags",
            "none" if f is None else flag_words(f.opt_level, f.overflow_checks, f.debug_assertions),
            flag_words(pin.flags["opt-level"], pin.flags["overflow-checks"], pin.flags["debug-assertions"]),
        ),
    ]
    if verified.miri is not None:  # Miri's version is compared only when Miri ran
        parts.append(("Miri", verified.miri.version, pin.miri_version))
    return "; ".join(f"{label} {was}, the pin says {now}" for label, was, now in parts if was != now)


#: Every field of a record a replay must give back. When and by which build of the
#: verifier it ran are not facts about the program.
_NOT_REPLAYED = frozenset({"verified_at", "verifier_version"})

_REVERIFY = " - re-verify it with `just verify` before it is scheduled (AC-7)"


def _without_host(rustc: str) -> str:
    return "\n".join(line for line in rustc.splitlines() if not line.startswith("host: "))


def _differences(stored: Verified, replayed: Verified, *, any_host: bool = False) -> list[str]:
    """The fields a replay gave back differently. With `any_host`, which of the
    pin's supported triples the run happened on is not compared (`target_triple`,
    and the `host:` line of `rustc`): the platform is not pinned (`pin.toml`), and
    the new run checks its host against the pin's triples itself."""

    def same(name: str) -> bool:
        a, b = getattr(stored, name), getattr(replayed, name)
        if any_host and name == "rustc":
            return _without_host(a) == _without_host(b)
        return a == b

    skip = _NOT_REPLAYED | ({"target_triple"} if any_host else set())
    return [f.name for f in dataclasses.fields(Verified) if f.name not in skip and not same(f.name)]


def _replayed(question: Question, runner: Runner, pin: sandbox.Pin) -> verify.Verdict:
    expect = verify.expect_from_record(question.verified)  # type: ignore[arg-type]
    if expect is None:  # check_question has already refused such a record
        raise ProvenanceError(f"{question.id}: the record does not say what the program does")
    return verify.verify(question, runner, expect=expect, pin=pin)


def _recording_refusal(question: Question, recordings: Path, pin: sandbox.Pin | None) -> str | None:
    """The record against `<recordings>/<id>.json`, the file `verify` wrote beside
    it (SPEC 3.2, 7.2). Refuses a record with no recording, legacy included; one
    whose recording's digests do not match the record and its `source`; and one
    whose recording, replayed through `StubRunner`, gives a different answer.

    It proves that record and recording agree, so an edit to only one of them is
    caught. It does not prove a toolchain produced either: an edit to both, with
    both digests recomputed, passes. Only `replay` catches that (G-2)."""
    qid = question.id
    path = recordings / f"{qid}.json"
    if not path.is_file():
        return f"{qid} has no recording{_REVERIFY}"
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        digests = (recorded["_source_sha256"], recorded["_record_sha256"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"{qid}'s recording cannot be read ({type(e).__name__}){_REVERIFY}"
    changed = [
        what
        for what, ok in (
            ("its source", digests[0] == verify.source_sha256(question.source)),
            ("its verified record", digests[1] == verify.record_sha256(question)),
        )
        if not ok
    ]
    if changed:
        return f"{qid} does not match its recording ({' and '.join(changed)} changed after `just verify` wrote it){_REVERIFY}"
    if pin is None:
        try:
            pin = sandbox.read_pin()
        except sandbox.PinError as e:
            return str(e)
    try:
        if question.verified.miri is None:  # type: ignore[union-attr]
            # Miri never ran, so its version is not part of this record (`is_stale`):
            # replay under the Miri the recording reports, not the pin's.
            recorded_miri = verify.parse_toolchain(recorded[TOOLCHAIN]["stdout"]).miri_version
            pin = dataclasses.replace(pin, miri_version=recorded_miri)
        verdict = _replayed(question, StubRunner(recordings), pin)
    except (verify.VerifyError, FixtureError, ProvenanceError) as e:
        return f"{qid}'s recording does not replay ({e}){_REVERIFY}"
    except (KeyError, TypeError, AttributeError) as e:  # a step missing a field it must have
        return f"{qid}'s recording does not replay (a step is malformed: {type(e).__name__} {e}){_REVERIFY}"
    if not verdict.accepted:
        return f"{qid} does not match its recording (replayed through the stub runner, it is rejected: {verdict.reason}){_REVERIFY}"
    assert verdict.verified is not None and question.verified is not None
    differ = _differences(question.verified, verdict.verified)
    if differ:
        return (
            f"{qid} does not match its recording (replayed through the stub runner, it gives a "
            f"different {', '.join(differ)}){_REVERIFY}"
        )
    return None


def _sandbox_runner(question: Question, pin: sandbox.Pin) -> Runner:
    """The runner `replay` uses: the real sandbox. The seam the tests replace."""
    return RealRunner({question.id: question.source}, pin=pin)


def replay(question: Question, *, pin: sandbox.Pin | None = None) -> str | None:
    """`schedule --replay`: run the question's source again in the sandbox under
    the current pin and refuse it if the new record differs from the stored one on
    anything but when it ran and on which supported host, or if the sandbox cannot
    run. Called after `refusal`
    has passed, before anything is sent. Needs Docker and the pinned image."""
    qid = question.id
    if pin is None:
        try:
            pin = sandbox.read_pin()
        except sandbox.PinError as e:
            return str(e)
    try:
        verdict = _replayed(question, _sandbox_runner(question, pin), pin)
    except (OSError, verify.ToolchainUnreadable) as e:
        return (
            f"{qid} was not replayed: `--replay` needs the sandbox ({e}); run "
            "`just sandbox-build`, or schedule without `--replay`"
        )
    except (verify.VerifyError, ProvenanceError) as e:
        return f"{qid} was not replayed: {e}"
    if not verdict.accepted:
        return f"{qid} does not match a new run in the sandbox (it is rejected: {verdict.reason}){_REVERIFY}"
    assert verdict.verified is not None and question.verified is not None
    differ = _differences(question.verified, verdict.verified, any_host=True)
    if differ:
        return f"{qid} does not match a new run in the sandbox (a different {', '.join(differ)}){_REVERIFY}"
    return None


def refusal(
    question: Question,
    club: str = DEFAULT_CLUB,
    *,
    pin: sandbox.Pin | None = None,
    recordings: Path | None = None,
) -> str | None:
    """Why this question cannot be scheduled, or `None` when it can.

    A hard error, never a warning: scheduling takes a question from the reserve
    (SPEC 3.3, `audit.in_reserve`: accepted, affirmed, unused) and a verified
    record. This names *which* part is missing, so the organizer knows what to do.
    A non-legacy record verified under a toolchain that no longer matches the pin
    is refused as stale (SPEC 7.2, AC-6, `verify.is_stale`); `pin` defaults to
    `pipeline/sandbox/pin.toml`, read only when a non-legacy record gets that far.
    The record must also pass the build's provenance check (AC-7,
    `verify.check_question`), which cannot see a self-consistent edit inside it,
    and then agree with its recording in `recordings` (default `bank/recordings/`;
    `_recording_refusal`), which sees an edit to the record alone. That check goes
    after the provenance check, so every refusal before it reads as it did.

    The rule that a question needs two trace steps to be affirmed is the affirm
    step's (SPEC 7.4, T-18), not this gate's; `fallback.bake` refuses a trace too
    short to walk on its own account.
    """
    qid = question.id
    if question.verified is None:
        return f"{qid} has no verified record, so it cannot be scheduled"
    used = question.used_by(club)
    if used is not None:
        return (
            f"{qid} was already used by {club} on {used.meetup_date} (room "
            f"{used.room_id}); a question is never run twice for a club"
        )
    review = question.review
    missing = [name for name in ("affirmed_by", "affirmed_at") if not getattr(review, name, None)]
    if missing:
        accepted = "" if is_accepted(question) else ", and it has not been accepted at review"
        return (
            f"{qid} is not affirmed - it has no {' and no '.join(missing)}{accepted} - and an "
            "unaffirmed question cannot be scheduled (AC-72)"
        )
    state = affirmation_state(question)
    if state == "stale":
        return (
            f"{qid} was affirmed, but its text changed after that - affirm it again at "
            "review, and an affirmation counts only for the text it was given to (GAP-24)"
        )
    if state == "unbound":
        return (
            f"{qid}'s affirmation records who and when but not what was affirmed - affirm "
            "it at review so the affirmation is bound to its text (GAP-24)"
        )
    if not is_accepted(question):
        return f"{qid} is affirmed but has not been accepted at review, so it cannot be scheduled"
    if not in_reserve(question, club):  # the checks above are in_reserve, spelled out
        return f"{qid} is not in the reserve, so it cannot be scheduled"
    return record_refusal(question, pin=pin, recordings=recordings)


def record_refusal(
    question: Question,
    *,
    pin: sandbox.Pin | None = None,
    recordings: Path | None = None,
) -> str | None:
    """The part of `refusal` about the record itself, in its order: the pin (AC-6),
    the provenance check (AC-7) and the recording (GAP-6). `refusal` runs it after
    the reserve's checks; `verify --check` runs it alone for `just demo`, which
    pushes a stored file rather than a question this module scheduled."""
    qid = question.id
    if question.verified is None:
        return f"{qid} has no verified record, so it cannot be scheduled"
    if not question.verified.legacy:  # a legacy record is exempt (SPEC 3.2) and needs no pin
        if pin is None:
            try:
                pin = sandbox.read_pin()
            except sandbox.PinError as e:
                return str(e)
        if is_stale(question.verified, pin):
            return (
                f"{qid} was verified under a toolchain that no longer matches the pin "
                f"({_pin_mismatch(question.verified, pin)}) - re-verify it with `just verify` "
                "before it is scheduled (AC-6)"
            )
    try:
        check_question(question)  # AC-7: after the gate's own refusals, so they read as they did
    except ProvenanceError as e:
        return str(e)
    return _recording_refusal(question, recordings or DEFAULT_BANK / verify.RECORDINGS, pin)


# --------------------------------------------------------------------------- #
# The arrangement (AC-23, G-1) - pure
# --------------------------------------------------------------------------- #


def _rng(*parts):
    """Deterministic, well-mixed stream. Ported from `build_deck.py:75-84`
    verbatim, kept here and not in `slot.py`, which holds the slot path alone."""
    seed = int(hashlib.blake2b("|".join(map(str, parts)).encode(), digest_size=8).hexdigest(), 16)

    def nxt(bound):
        nonlocal seed
        seed = (seed * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
        return (seed >> 33) % bound

    return nxt


def _shuffled(items: Sequence[Any], *seed_parts: str) -> list[Any]:
    """Fisher-Yates on `_rng`, as `build_deck.py`'s `shuffled`."""
    out = list(items)
    nxt = _rng(*seed_parts)
    for i in range(len(out) - 1, 0, -1):
        j = nxt(i + 1)
        out[i], out[j] = out[j], out[i]
    return out


def arrange(question: Question, day: date) -> Question:
    """The question in the wall's order for the meetup on `day`.

    The correct option sits at `slot_for_day(day)` - the date and nothing else.
    The four others are shuffled on (date, question id), so whatever order the
    generator wrote them in cannot become a tell beside the answer. Every input is
    the date and the record: no history, no ledger, no bank state, no previous
    slot. `why_tempting` rides on each option and moves with it.
    """
    slot = slot_for_day(day)
    correct = correct_index(question)
    if correct is None:
        raise BankError(f"{question.id}: no option matches the verified answer, so it cannot be arranged")
    others = [o for i, o in enumerate(question.options) if i != correct]
    options = _shuffled(others, "distractors", day.isoformat(), question.id)
    options.insert(slot, question.options[correct])
    arranged = dataclasses.replace(question, options=tuple(options))
    if correct_index(arranged) != slot:
        raise BankError(f"{question.id}: the arranged answer is not at the slot the date draws")
    return arranged


def bank_order(question: Question, arranged: Question) -> list[int]:
    """Where each of the wall's options sits in the bank: slot k holds the bank's
    option `bank_order(...)[k]`.

    The push carries it because the affirmation digest covers the options in the
    bank's order, and the room checks the digest itself (ADR-0005 item 9): it puts
    the options back with this, then hashes. Matched by text, which
    `validate_question` keeps unique.
    """
    texts = [o.text for o in question.options]
    order = [texts.index(o.text) for o in arranged.options]
    if sorted(order) != list(range(len(texts))):
        raise BankError(f"{question.id}: the arranged options are not the bank's options")
    return order


# --------------------------------------------------------------------------- #
# The channel (SPEC 8.3, AC-101)
# --------------------------------------------------------------------------- #


def admin_token(environ: dict[str, str] | None = None) -> str:
    """The token, stripped. A value that cannot travel in an HTTP header (a stray
    newline inside it, a non-ASCII character) is refused here, without echoing it,
    because `http.client` would otherwise raise with the header in its message."""
    value = (os.environ if environ is None else environ).get(TOKEN_ENV, "").strip()
    if not value:
        raise ScheduleError(
            f"{TOKEN_ENV} is not set in the environment; the room's admin channel needs it "
            "(see pipeline/README.md, Scheduling a meetup)"
        )
    if not _TOKEN_CHARS.fullmatch(value):
        raise ScheduleError(
            f"{TOKEN_ENV} holds characters a token cannot have (spaces, control characters "
            "or non-ASCII); check the value you exported"
        )
    return value


def room_url(room: str, path: str) -> str:
    """Append a path to an HTTPS base URL or a loopback HTTP base URL."""
    # Reject bare delimiters too, since the path is appended as text.
    if "?" in room or "#" in room:
        raise ScheduleError("--room must be a base URL without a query or fragment")
    parts = urllib.parse.urlsplit(room)
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK):
        return f"{room.rstrip('/')}{path}"
    raise ScheduleError(
        f"{room!r} is not an https URL (plain http is for a room on this machine), "
        "and the admin token is sent over TLS only"
    )


def _call(method: str, url: str, token: str, body: bytes | None = None) -> tuple[int, bytes]:
    """One admin request, retried on connection failures, 5xx, 408 and 429.

    Returns the room's status and body for anything that is the room's answer
    (2xx, 4xx). A 3xx is not followed (`_NoRedirects`) and is refused here.
    Raises `ScheduleError` once the retries are spent.
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    attempts = len(RETRY_WAITS) + 1
    last = ""
    for attempt in range(attempts):
        if attempt:
            _sleep(RETRY_WAITS[attempt - 1])
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with _urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as e:
            status, payload = e.code, e.read() if e.fp is not None else b""
            e.close()
            if 300 <= status < 400:
                raise ScheduleError(
                    f"{method} {url}: the room answered with a redirect ({status}), which is "
                    "not followed with the admin token; give the room's own URL"
                ) from None
            if status < 500 and status not in RETRIED_4XX:
                return status, payload
            last = f"the room answered {status}"
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            # The class name only: a message here may quote what was sent.
            reason = getattr(e, "reason", None)
            last = f"the room could not be reached ({reason if isinstance(reason, str) else type(e).__name__})"
        except (ValueError, UnicodeError) as e:
            # http.client refuses a header it cannot send with the header in its
            # message; the token is in that header, so the message is dropped.
            raise ScheduleError(
                f"{method} {url}: the request could not be sent ({type(e).__name__})"
            ) from None
    raise ScheduleError(f"{method} {url}: {last}, after {attempts} attempts")


def _reason(payload: bytes, fallback_text: str) -> str:
    try:
        reason = json.loads(payload.decode("utf-8")).get("reason")
    except (ValueError, AttributeError, UnicodeDecodeError):
        reason = None
    return reason if isinstance(reason, str) and reason else fallback_text


def _refused_token(status: int) -> ScheduleError:
    return ScheduleError(
        f"the room refused the admin token ({status}); the value in {TOKEN_ENV} is not the room's"
    )


def push(
    arranged: Question,
    room: str,
    token: str,
    meetup_date: date,
    club: str = DEFAULT_CLUB,
    order: Sequence[int] | None = None,
) -> str:
    """`PUT` the arranged record to the room, for `club`: `/admin/questions/{id}`
    for the default club, `/admin/clubs/{club}/questions/{id}` for another (D-26).
    The record is the question arranged for that club's meetup date, so it is kept
    per club and one club's push never replaces another's. `meetup_date` is the
    date it was arranged for, sent as `meetup_date`; the room requires it and
    offers the record only on that date (SPEC §8.5). `order` is
    `bank_order(question, arranged)`, sent as `bank_order` so the room can check
    the affirmation against the bank's order; without it the room reads the
    options as already in that order. Returns `new` or `replaced`; raises
    `ScheduleError` with the room's reason on a refusal (an unaffirmed or stale
    question among them)."""
    club = canonical_club(club)
    path = f"/admin/questions/{arranged.id}" if club == DEFAULT_CLUB else f"/admin/clubs/{club}/questions/{arranged.id}"
    url = room_url(room, path)
    record = question_to_dict(arranged)
    record["meetup_date"] = meetup_date.isoformat()
    if order is not None:
        record["bank_order"] = list(order)
    body = json.dumps(record, ensure_ascii=False).encode("utf-8")
    status, payload = _call("PUT", url, token, body)
    if status in (200, 201):
        try:
            answer = json.loads(payload.decode("utf-8")).get("scheduled")
        except (ValueError, AttributeError, UnicodeDecodeError):
            answer = None
        return answer if answer in ("new", "replaced") else ("new" if status == 201 else "replaced")
    if status == 401:
        raise _refused_token(status)
    if status in (400, 409, 413):
        raise ScheduleError(_reason(payload, f"the room refused the record ({status})").replace(token, "[redacted]"))
    raise ScheduleError(f"the room answered {status} to the push")


def pull_used(room: str, token: str) -> list[dict[str, Any]]:
    """`GET {room}/admin/used`: `[{club, question_id, used: {...}}]`."""
    url = room_url(room, "/admin/used")
    status, payload = _call("GET", url, token)
    if status == 401:
        raise _refused_token(status)
    if status != 200:
        raise ScheduleError(f"the room answered {status} to the ledger request")
    try:
        entries = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ScheduleError("the room's ledger is not JSON") from None
    if not isinstance(entries, list) or not all(
        isinstance(e, dict) and isinstance(e.get("question_id"), str) and isinstance(e.get("used"), dict)
        for e in entries
    ):
        raise ScheduleError("the room's ledger is not a list of {club, question_id, used} entries")
    return entries


# --------------------------------------------------------------------------- #
# The reserve (AC-75, AC-76, SPEC 3.3)
# --------------------------------------------------------------------------- #


def today_in_new_york() -> date:
    return datetime.now(MEETUP_ZONE).date()


def reserve_lines(
    questions: Iterable[Question],
    *,
    lead_time: int = DEFAULT_LEAD_TIME,
    threshold: int | None = None,
    today: date | None = None,
    club: str = DEFAULT_CLUB,
) -> list[str]:
    """The reserve count, its trend, and the warning when it is low.

    The count is `audit.in_reserve`: accepted, affirmed, unused. The bank keeps no
    series of past counts, so the trend is read from what it does hold: what is
    coming in (accepted and awaiting affirmation, not yet reviewed) against what
    went out (used in the last 90 days). The warning fires when the reserve is
    below the threshold - by default the lead time's worth of meetups at one
    question a meetup - so it comes while there is still a meetup to act in.
    """
    questions = list(questions)
    today = today or today_in_new_york()
    threshold = lead_time * QUESTIONS_PER_MEETUP if threshold is None else threshold
    ready = sum(1 for q in questions if in_reserve(q, club))
    awaiting = sum(1 for q in questions if q.used_by(club) is None and is_accepted(q) and not in_reserve(q, club))
    unreviewed = sum(1 for q in questions if q.used_by(club) is None and (q.review is None or q.review.status is None))
    since = today - timedelta(days=TREND_DAYS)
    used_recently = 0
    for q in questions:
        used = q.used_by(club)
        if used is not None:
            try:
                if date.fromisoformat(used.meetup_date) >= since:
                    used_recently += 1
            except ValueError:
                pass
    runway = ready // QUESTIONS_PER_MEETUP
    lines = [
        f"reserve ({club}): {ready} ready (accepted, affirmed, unused) - "
        f"{runway} meetup{'s' if runway != 1 else ''} of runway at one question a meetup",
        f"trend: +{awaiting} accepted awaiting affirmation, +{unreviewed} not yet reviewed, "
        f"-{used_recently} used in the last {TREND_DAYS} days",
    ]
    if ready < threshold:
        lines.append(
            f"warning: {ready} ready is below the threshold of {threshold} - generate and "
            f"review now; the lead time is {lead_time} meetup{'s' if lead_time != 1 else ''}"
        )
    return lines


# --------------------------------------------------------------------------- #
# Sync (AC-92, SPEC 3.1's used row)
# --------------------------------------------------------------------------- #


@dataclasses.dataclass
class SyncResult:
    written: list[str] = dataclasses.field(default_factory=list)
    unchanged: list[str] = dataclasses.field(default_factory=list)
    skipped: list[str] = dataclasses.field(default_factory=list)
    refused: list[str] = dataclasses.field(default_factory=list)
    report: list[dict[str, Any]] = dataclasses.field(default_factory=list)


def merge_used(bank_dir: Path, entries: Sequence[dict[str, Any]]) -> SyncResult:
    """Write each ledger entry's `used` onto its bank record, under its club.

    A question is used *per club* (D-26, AC-105): the key is `(club, question)`.
    Idempotent: a record already holding `used` for that club from the same room
    is left as it is. A club's record the ledger names with a different room - or
    the ledger naming one question under two rooms for one club - is *never twice*
    broken: it is refused, nothing is written to it, and the rest carry on. Another
    club's record is never touched. Ids not in the bank (the CI harness's
    `smoke-q3`, `burst-q3`) are listed and skipped. An entry from a room that
    predates clubs names none, and is the default club's.

    The record is merged at the dict level and read back through
    `bank.question_from_dict`, so the room's JSON is parsed by the bank's one
    reader and this module builds no `used` record of its own.

    A club is read as the room reads it: a room still running the build from
    before ADR-0005 item 8 names the default club `nyc`, and that is written as
    `rustnyc`. An entry whose club is not a slug at all is refused.
    """
    result = SyncResult()
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in entries:
        club = club_slug(entry.get("club", DEFAULT_CLUB))
        if club is None:
            result.refused.append(
                f"{entry['question_id']}: the room's ledger names club {entry.get('club')!r}, "
                "which is not a club slug, so nothing was written"
            )
            continue
        by_key.setdefault((club, entry["question_id"]), []).append(entry["used"])

    known = {q.id: q for q in load_bank(bank_dir)}
    for (club, qid), records in by_key.items():
        question = known.get(qid)
        if question is None:
            if qid not in result.skipped:
                result.skipped.append(qid)
            continue
        rooms = sorted({str(r.get("room_id")) for r in records})
        if len(rooms) > 1:
            result.refused.append(
                f"{qid}: the room's ledger has it released by {len(rooms)} rooms for {club} "
                f"({', '.join(rooms)}); a question is never run twice for a club, so nothing was written"
            )
            continue
        incoming = {**records[0], "club": club}
        held = question.used_by(club)
        if held is not None:
            if held.room_id == incoming.get("room_id"):
                stored = next(u for u in question_to_dict(question)["used"] if u["club"] == club)
                if stored != {k: v for k, v in incoming.items() if v is not None}:
                    result.refused.append(
                        f"{qid}: the bank's used record for {club}, room {held.room_id}, differs "
                        "from the room's ledger for the same room; the record is written once, "
                        "so nothing was changed"
                    )
                    continue
                result.unchanged.append(qid)
                result.report.append(_report_row(question, club))
                continue
            result.refused.append(
                f"{qid}: the bank already records it used by {club} in room {held.room_id} on "
                f"{held.meetup_date}, and the room's ledger says room "
                f"{incoming.get('room_id')}; a question is never run twice for a club, so nothing was written"
            )
            continue
        data = question_to_dict(question)
        data["used"] = [*data.get("used", []), incoming]
        try:
            merged = question_from_dict(data)
        except (BankError, KeyError, TypeError) as e:
            result.refused.append(f"{qid}: the room's used record does not read as one ({e})")
            continue
        save_question(bank_dir, merged)
        known[qid] = merged
        result.written.append(qid)
        result.report.append(_report_row(merged, club))
    return result


def _report_row(question: Question, club: str) -> dict[str, Any]:
    used = question.used_by(club)
    return {
        "club": club,
        "question_id": question.id,
        "meetup_date": used.meetup_date,
        "room_id": used.room_id,
        "fit": used.fit,
        "affirmed_by": used.affirmed_by,
    }


def ledger_report(result: SyncResult) -> list[str]:
    """SPEC 3.1: every synced record, and any room whose fit was not *fits*."""
    lines: list[str] = []
    if not result.report:
        lines.append("ledger: the room has released no bank question since it last started")
    for r in result.report:
        who = f", affirmed by {r['affirmed_by']}" if r.get("affirmed_by") else ""
        lines.append(f"used: {r['question_id']} by {r['club']} on {r['meetup_date']}, room {r['room_id']}{who}")
    for r in result.report:
        if r["fit"] is None:
            lines.append(
                f"fit: room {r['room_id']} ({r['question_id']}) - the wall never reported a verdict"
            )
        elif r["fit"] != "fits":
            lines.append(f"fit: room {r['room_id']} ({r['question_id']}) - {r['fit']}")
    for qid in result.skipped:
        lines.append(f"skipped: {qid} is not in the bank")
    return lines


# --------------------------------------------------------------------------- #
# The command line
# --------------------------------------------------------------------------- #


def _print_reserve(bank_dir: Path, args: argparse.Namespace) -> None:
    for line in reserve_lines(load_bank(bank_dir), lead_time=args.lead_time, threshold=args.threshold, club=args.club):
        print(line)


def home_link_for(
    club: str, explicit: str | None = None, *, default_club_link: str = fallback.DEFAULT_HOME_LINK
) -> str:
    """The take-it-home link a club's fallback shows: its own page, `/last/{club}`;
    the default club's is `/last`. An explicit `--home-link` wins (D-26)."""
    if explicit:
        return explicit
    club = canonical_club(club)
    return default_club_link if club == DEFAULT_CLUB else f"{default_club_link}/{club}"


def _schedule(args: argparse.Namespace) -> int:
    if not CLUB_SLUG.fullmatch(args.club):
        raise ScheduleError(f"{args.club!r} is not a club name (a-z, 0-9 and -, 1 to 24)")
    question = load_question(args.bank, args.question_id)
    why = refusal(question, args.club, recordings=args.bank / verify.RECORDINGS)
    if not why and args.replay:
        why = replay(question)
    if why:
        raise ScheduleError(why)
    out = Path(args.out).resolve()
    if out == REPO or REPO in out.parents:
        raise ScheduleError(
            f"{args.out} is inside the repository; the fallback and its sheet hold the answer, "
            "so they are written outside it"
        )
    token = None
    default_club_link = fallback.DEFAULT_HOME_LINK
    if not args.no_push:
        default_club_link = room_url(args.room, "/last")
        token = admin_token()
    home_link = home_link_for(args.club, args.home_link, default_club_link=default_club_link)
    arranged = arrange(question, args.date)
    # Render both files before anything is sent, so a record the fallback refuses
    # is refused before the room ever sees it.
    fallback.build_html(arranged, home_link=home_link)
    fallback.host_sheet(arranged)

    answer = "not pushed (--no-push)"
    if token is not None:
        answer = f"scheduled: {push(arranged, args.room, token, args.date, args.club, bank_order(question, arranged))}"
    try:
        page, sheet = fallback.write_fallback(
            arranged, Path(args.out) / f"{arranged.id}.html", home_link=home_link
        )
    except OSError as e:
        held = "the room holds the record, but " if token is not None else ""
        raise ScheduleError(
            f"{held}the fallback and host sheet may not both be in {args.out} "
            f"({type(e).__name__}: {e.strerror or 'write failed'})"
        ) from None
    print(f"{arranged.id} for {args.date.isoformat()}")
    print(answer)
    print(page)
    print(sheet)
    return 0


# --------------------------------------------------------------------------- #
# The club rename (ADR-0005 item 8)
# --------------------------------------------------------------------------- #


@dataclasses.dataclass
class ClubMigration:
    """What `migrate_clubs` found, and on `--write` what it did."""

    rewrites: list[str] = dataclasses.field(default_factory=list)
    backups: list[Path] = dataclasses.field(default_factory=list)
    written: list[Path] = dataclasses.field(default_factory=list)
    refused: list[str] = dataclasses.field(default_factory=list)


def migrate_clubs(bank_dir: Path, *, write: bool = False, backup_dir: Path | None = None) -> ClubMigration:
    """Rewrite each bank used record that names an old club slug (`CLUB_ALIASES`)
    to the club it became: `nyc` to `rustnyc` (ADR-0005 item 8).

    A dry run unless `write`. Every record must first read through the bank's
    own reader; one that does not is refused by name and nothing is written to
    any file. The rewrite changes club values and nothing else, in the file's own
    key order. A record with no club is left as it is: it already reads as the
    default club. With `write`, every file to be changed is first copied byte
    for byte into `backup_dir` (by default `bank/backups/club-rename-<UTC time>/`,
    which `load_bank` never reads), and a backup that already exists is never
    overwritten. Each rewrite is staged beside its file and checked before any
    file is replaced, and each replacement is whole (`os.replace`), so a failed
    write leaves every record as it was. Run twice, the second run finds
    nothing and writes nothing.
    """
    result = ClubMigration()
    directory = Path(bank_dir) / QUESTIONS_DIR
    planned: list[tuple[Path, bytes, dict[str, Any]]] = []
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        original = path.read_bytes()
        try:
            data = json.loads(original.decode("utf-8"))
            question_from_dict(data)
        except (BankError, KeyError, TypeError, ValueError) as e:
            result.refused.append(f"{path.name}: does not read as a bank record ({e}), so nothing was written")
            continue
        used = data.get("used")
        records = [used] if isinstance(used, dict) else used or []
        changed = False
        for n, raw in enumerate(records):
            old = raw.get("club")
            if isinstance(old, str) and old in CLUB_ALIASES:
                raw["club"] = CLUB_ALIASES[old]
                result.rewrites.append(f"{data['id']}: used[{n}].club {old} -> {raw['club']}")
                changed = True
        if changed:
            planned.append((path, original, data))
    if result.refused or not write or not planned:
        return result

    stamp = datetime.now(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = Path(backup_dir) if backup_dir else Path(bank_dir) / "backups" / f"club-rename-{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for path, original, _ in planned:
        target = backup_dir / path.name
        try:
            with open(target, "xb") as f:
                f.write(original)
        except FileExistsError:
            raise ScheduleError(
                f"{target} already exists and a backup is never overwritten; nothing was rewritten"
            ) from None
        result.backups.append(target)
    # Stage every rewrite (not `*.json`, so `load_bank` never reads one) and
    # check it reads as the record did, before any original is touched.
    staged: list[tuple[Path, Path]] = []
    try:
        for path, original, data in planned:
            tmp = path.with_name(f"{path.name}.club-rename")
            staged.append((tmp, path))
            _write_json(tmp, data)
            before = question_from_dict(json.loads(original.decode("utf-8")))
            if question_from_dict(json.loads(tmp.read_text(encoding="utf-8"))).used != before.used:
                raise ScheduleError(f"{path.name}: the rewritten record reads differently, so nothing was rewritten")
    except (OSError, ScheduleError) as e:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        if isinstance(e, ScheduleError):
            raise
        raise ScheduleError(f"a rewrite could not be written ({e}); nothing was rewritten") from None
    for tmp, path in staged:
        try:
            os.replace(tmp, path)
        except OSError as e:
            for rest, _ in staged:
                rest.unlink(missing_ok=True)
            done = ", ".join(p.name for p in result.written) or "none"
            raise ScheduleError(
                f"{path.name} could not be replaced ({e}); already rewritten: {done}. Each file is whole "
                "and reads the same either way; run migrate-club --write again to finish"
            ) from None
        result.written.append(path)
    return result


def _migrate_club(args: argparse.Namespace) -> int:
    result = migrate_clubs(args.bank, write=args.write, backup_dir=args.backup_dir)
    for line in result.refused:
        print(f"popquiz.schedule: refused {line}", file=sys.stderr)
    if result.refused:
        return 1
    old = ", ".join(sorted(CLUB_ALIASES))
    if not result.rewrites:
        print(f"nothing to migrate: no used record names an old club slug ({old})")
        return 0
    if not args.write:
        for line in result.rewrites:
            print(f"would rewrite {line}")
        print(f"dry run: nothing written; --write rewrites {len(result.rewrites)} record(s), backing up each file first")
        return 0
    for line in result.rewrites:
        print(f"rewrote {line}")
    for path in result.backups:
        print(f"backup: {path}")
    return 0


def _sync(args: argparse.Namespace) -> int:
    entries = pull_used(args.room, admin_token())
    result = merge_used(args.bank, entries)
    for line in ledger_report(result):
        print(line)
    for line in result.refused:
        print(f"popquiz.schedule: refused {line}", file=sys.stderr)
    return 1 if result.refused else 0


def _meetup_date(text: str) -> date:
    if not _ISO_DATE.fullmatch(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not a date in YYYY-MM-DD form")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date in YYYY-MM-DD form") from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="popquiz.schedule",
        description="Schedule one question for a meetup, and sync the used ledger back (SPEC 7.7, 8.3).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--bank", type=Path, default=DEFAULT_BANK, help="the bank directory")
        p.add_argument("--club", default=DEFAULT_CLUB,
                       help="the club the question is for (default rustnyc; nyc reads as rustnyc): "
                       "never twice is per club (D-26)")
        p.add_argument("--lead-time", type=int, default=DEFAULT_LEAD_TIME,
                       help="meetups of warning before the reserve runs out (default 2)")
        p.add_argument("--threshold", type=int, default=None,
                       help="warn below this many ready questions (default: the lead time)")

    s = sub.add_parser("schedule", help="push one affirmed question and write its fallback")
    s.add_argument("question_id")
    s.add_argument("--date", type=_meetup_date, required=True, help="the meetup's date, YYYY-MM-DD")
    where = s.add_mutually_exclusive_group(required=True)
    where.add_argument("--room", help="the room's base URL")
    where.add_argument("--no-push", action="store_true",
                       help="write the fallback and host sheet only, for a night the room cannot be reached")
    s.add_argument("--out", type=Path, required=True, help="the directory the fallback and sheet go in")
    s.add_argument("--home-link", default=None,
                   help="the take-it-home link (default: the club's own page, /last for rustnyc, /last/<club> otherwise)")
    s.add_argument("--replay", action="store_true",
                   help="also run the question again in the sandbox under the current pin, and refuse it "
                   "if the run disagrees with the record (needs Docker and the pinned image)")
    common(s)

    y = sub.add_parser("sync", help="pull the room's used ledger into the bank")
    y.add_argument("--room", required=True, help="the room's base URL")
    common(y)

    r = sub.add_parser("reserve", help="print the reserve count, trend and warning")
    common(r)

    m = sub.add_parser("migrate-club",
                       help="rewrite bank used records under an old club slug (nyc) to rustnyc; a dry run unless --write")
    m.add_argument("--bank", type=Path, default=DEFAULT_BANK, help="the bank directory")
    m.add_argument("--write", action="store_true", help="rewrite the records, backing up each file first")
    m.add_argument("--backup-dir", type=Path, default=None,
                   help="where the backups go (default: <bank>/backups/club-rename-<UTC time>)")

    args = parser.parse_args(argv)
    try:
        if args.command == "migrate-club":
            return _migrate_club(args)
        club = club_slug(args.club)
        if club is None:
            raise ScheduleError(f"{args.club!r} is not a club name (a-z, 0-9 and -, 1 to 24)")
        args.club = club
        _print_reserve(args.bank, args)
        if args.command == "schedule":
            return _schedule(args)
        if args.command == "sync":
            return _sync(args)
        return 0
    except (ScheduleError, BankError) as e:
        print(f"popquiz.schedule: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
