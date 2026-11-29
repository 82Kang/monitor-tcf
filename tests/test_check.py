"""Tests over payloads captured verbatim from the live ActiveNet API.

tests/fixtures/sessions.json holds one real activity item per status the site was
observed to emit, so the classifier is exercised against the actual shapes rather
than hand-written guesses.
"""

import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check  # noqa: E402

FIXTURES = json.load(
    open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "sessions.json"))
)

CFG = dict(check.DEFAULT_CONFIG, name_match="E-TCF CANADA", min_test_date="2026-09-14")
NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)


def s(key):
    return check.Session(FIXTURES[key])


# --------------------------- classification --------------------------------- #


def test_full_session_is_not_available():
    full = s("Full")
    assert full.status == "Full"
    assert (full.enrolled, full.capacity) == (5, 5)
    assert full.spots == 0
    assert full.available is False


def test_open_session_is_available_with_seat_count():
    open_one = s("OPEN")
    assert open_one.status == ""
    assert open_one.spots == open_one.capacity - open_one.enrolled > 0
    assert open_one.available is True
    assert "spots left" in open_one.seats_label


def test_ended_closed_and_in_progress_are_blocked():
    for key in ("Ended", "Closed", "In progress"):
        assert s(key).available is False, key


def test_starting_soon_stays_bookable():
    # "Starting soon" describes timing, not capacity - it must not suppress an alert.
    session = s("Starting soon")
    assert session.status == "Starting soon"
    assert session.available is True


def test_unlimited_capacity_has_no_seat_maths():
    unlimited = s("UNLIMITED")
    assert unlimited.capacity == check.UNLIMITED
    assert unlimited.spots is None
    assert unlimited.available is True
    assert unlimited.seats_label == "unlimited spots"


def test_zero_seats_left_without_a_full_tag_is_still_unavailable():
    raw = dict(FIXTURES["OPEN"], total_open=6, already_enrolled=6)
    raw["urgent_message"] = {"status_description": ""}
    assert check.Session(raw).available is False


def test_undated_sessions_are_flagged_not_dropped():
    assert s("Ended").undated is True
    assert s("OPEN").undated is False


# ------------------------------- filtering ---------------------------------- #


class FakeClient:
    """Stands in for ActiveNet: one parent with the given sub-activities."""

    def __init__(self, subs, name="E-TCF CANADA - 4 modules"):
        self._subs = subs
        self._name = name

    def search(self):
        return [{"id": 1, "name": self._name, "num_of_sub_activities": len(self._subs)}]

    def subs(self, parent_id):
        return self._subs


def test_cutoff_excludes_earlier_test_dates():
    dated = dict(FIXTURES["OPEN"])  # 2026-11-02
    cfg = dict(CFG, min_test_date="2026-12-01")
    assert check.collect(FakeClient([dated]), cfg) == []

    cfg = dict(CFG, min_test_date="2026-11-02")  # boundary is inclusive
    assert len(check.collect(FakeClient([dated]), cfg)) == 1


def test_name_filter_excludes_other_courses():
    client = FakeClient([dict(FIXTURES["OPEN"])], name="TCF Preparation")
    assert check.collect(client, CFG) == []


def test_undated_session_survives_the_cutoff_when_enabled():
    undated = dict(FIXTURES["Starting soon"])
    assert len(check.collect(FakeClient([undated]), dict(CFG, alert_undated=True))) == 1
    assert check.collect(FakeClient([undated]), dict(CFG, alert_undated=False)) == []


def test_activity_without_subs_is_treated_as_its_own_session():
    flat = dict(FIXTURES["OPEN"], name="E-TCF CANADA - 4 modules")
    flat["num_of_sub_activities"] = 0

    class Flat(FakeClient):
        def search(self):
            return [flat]

        def subs(self, parent_id):  # must never be called
            raise AssertionError("subs() should not be called for a flat activity")

    assert len(check.collect(Flat([]), CFG)) == 1


# ---------------------------- alert decisions ------------------------------- #


def state_with(session_id, available, last_alert=None):
    return {
        "sessions": {
            session_id: {"available": available, "last_alert": last_alert}
        }
    }


def test_new_session_alerts_once():
    session = s("OPEN")
    alerts, next_state = check.decide([session], {"sessions": {}}, CFG, NOW)
    assert [r for _, r in alerts] == ["new"]
    # decide() must NOT claim it was sent; only delivery does that.
    assert next_state[session.id]["last_alert"] is None
    check.mark_delivered(next_state, alerts, NOW)
    assert next_state[session.id]["last_alert"] == NOW.isoformat()


def test_full_to_open_transition_alerts():
    session = s("OPEN")
    alerts, _ = check.decide([session], state_with(session.id, False), CFG, NOW)
    assert [r for _, r in alerts] == ["reopened"]


def test_no_repeat_alert_while_it_stays_open():
    session = s("OPEN")
    prior = state_with(session.id, True, last_alert=(NOW - timedelta(minutes=20)).isoformat())
    alerts, _ = check.decide([session], prior, CFG, NOW)
    assert alerts == []


def test_reminder_after_the_configured_gap():
    session = s("OPEN")
    prior = state_with(session.id, True, last_alert=(NOW - timedelta(hours=7)).isoformat())
    alerts, _ = check.decide([session], prior, dict(CFG, reminder_hours=6), NOW)
    assert [r for _, r in alerts] == ["reminder"]


def test_full_session_clears_its_alert_timestamp_so_reopening_fires():
    full = s("Full")
    prior = state_with(full.id, True, last_alert=NOW.isoformat())
    alerts, next_state = check.decide([full], prior, CFG, NOW)
    assert alerts == []
    assert next_state[full.id]["available"] is False
    assert next_state[full.id]["last_alert"] is None


# ------------------------------- messages ----------------------------------- #


def test_message_contains_the_actionable_details():
    session = s("OPEN")
    text = check.format_alerts([(session, "reopened")])
    assert session.number in text
    assert session.date_label in text
    assert "spots left" in text
    assert session.url in text.replace("&amp;", "&")


def test_undated_message_carries_the_warning():
    text = check.format_alerts([(s("Starting soon"), "new")])
    assert "No machine-readable date" in text


def test_one_message_covers_every_session():
    text = check.format_alerts([(s("OPEN"), "new"), (s("Starting soon"), "new")])
    assert text.count("🎟") == 2


def test_ampersands_in_urls_are_escaped_for_telegram_html():
    text = check.format_alerts([(s("OPEN"), "new")])
    assert "wishlist_id=0&amp;locale" in text or "&" not in s("OPEN").url


# --------------------------- failure handling ------------------------------- #


def _paths(tmp_path, **cfg_overrides):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(dict(CFG, **cfg_overrides)))
    state = tmp_path / "state.json"
    state.write_text(json.dumps(check.empty_state()))
    return ["--config", str(cfg), "--state", str(state)], state


def _boom(cfg, attempts=3):
    raise RuntimeError("network is down")


def test_failures_alert_once_at_the_threshold_then_stay_quiet(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path, failure_alert_after=2)
    sent = []
    monkeypatch.setattr(check, "fetch_with_retry", _boom)
    monkeypatch.setattr(check, "telegram_send", lambda t, c, text, **kw: sent.append(text))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")

    assert check.main(argv) == 0            # 1st failure: below threshold
    assert sent == []
    assert check.main(argv) == 0            # 2nd: fires
    assert len(sent) == 1 and "failing" in sent[0]
    assert check.main(argv) == 0            # 3rd: no repeat spam
    assert len(sent) == 1
    assert json.loads(state.read_text())["consecutive_failures"] == 3


def test_exit_code_stays_zero_so_the_state_commit_still_runs(tmp_path, monkeypatch):
    argv, _ = _paths(tmp_path)
    monkeypatch.setattr(check, "fetch_with_retry", _boom)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert check.main(argv) == 0


def test_recovery_is_announced_after_a_failure_alert(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path, failure_alert_after=1)
    sent = []
    monkeypatch.setattr(check, "telegram_send", lambda t, c, text, **kw: sent.append(text))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")

    monkeypatch.setattr(check, "fetch_with_retry", _boom)
    check.main(argv)
    assert "failing" in sent[0]

    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [])
    check.main(argv)
    assert any("recovered" in text for text in sent)
    saved = json.loads(state.read_text())
    assert saved["consecutive_failures"] == 0 and saved["failure_alerted"] is False


def test_dry_run_never_sends_or_writes(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path)
    before = state.read_text()
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [s("OPEN")])
    monkeypatch.setattr(
        check, "telegram_send",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dry run must not send")),
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    assert check.main(argv + ["--dry-run"]) == 0
    assert state.read_text() == before


# ------------------------ parent containers are not seats -------------------- #
#
# The listing shows "E-TCF CANADA - 4 modules" twice: once as a collapsed
# container and once as the real dated sitting inside it, which is the row that
# carries the price and the Enroll link. Only the inner one is bookable.

CONTAINER = {
    "id": 129936,
    "name": "E-TCF CANADA - 4 modules",
    "parent_activity": True,
    "num_of_sub_activities": 2,
    "date_range_start": "",
    "date_range": "",
    "total_open": 6,
    "already_enrolled": 3,
    "urgent_message": {"status_description": ""},
    "fee": {"label": "$400.00"},
}


def test_container_row_is_never_reported_as_a_session():
    inner = dict(FIXTURES["OPEN"], name="E-TCF CANADA - 4 modules")

    class Listing:
        def search(self):
            return [dict(CONTAINER)]

        def subs(self, parent_id):
            return [inner]

    got = check.collect(Listing(), CFG)
    assert [x.id for x in got] == [str(inner["id"])]


def test_container_claiming_zero_subs_is_still_expanded_not_booked():
    # Real shape on this site: E-TEF CANADA rows report parent_activity=True
    # alongside num_of_sub_activities=0. Reading the count alone turned the
    # container itself into a dateless "available" session.
    empty = dict(CONTAINER, num_of_sub_activities=0)

    class Listing:
        def __init__(self):
            self.expanded = False

        def search(self):
            return [empty]

        def subs(self, parent_id):
            self.expanded = True
            return []

    listing = Listing()
    assert check.collect(listing, CFG) == []
    assert listing.expanded, "the container must be expanded, not treated as a seat"


def test_a_container_nested_in_sub_results_is_skipped():
    class Listing:
        def search(self):
            return [dict(CONTAINER)]

        def subs(self, parent_id):
            return [dict(CONTAINER, id=999), dict(FIXTURES["OPEN"])]

    got = check.collect(Listing(), CFG)
    assert [x.id for x in got] == [str(FIXTURES["OPEN"]["id"])]


def test_genuinely_flat_activity_is_still_booked_directly():
    flat = dict(FIXTURES["OPEN"], name="E-TCF CANADA - 4 modules")
    flat["parent_activity"] = False
    flat["num_of_sub_activities"] = 0

    class Listing:
        def search(self):
            return [flat]

        def subs(self, parent_id):
            raise AssertionError("a flat activity must not be expanded")

    assert len(check.collect(Listing(), CFG)) == 1


# ------------------ unknown statuses must default to bookable ---------------- #
#
# status_description doubles as an urgency banner, so new strings appear without
# warning. Anything not on the blocking list has to stay bookable: a whitelist of
# known-good values would silently swallow a real opening.


def test_cancelled_is_blocked():
    assert s("Cancelled").available is False


def test_low_seat_urgency_banner_is_still_bookable():
    low = s("LowSeats")
    assert "space" in low.status.lower()
    assert low.available is True
    assert low.spots > 0


def test_an_unheard_of_status_does_not_suppress_an_alert():
    raw = dict(FIXTURES["OPEN"])
    raw["urgent_message"] = {"status_description": "Almost gone!!"}
    assert check.Session(raw).available is True


# ---------------- cutoff x availability, end to end through decide() --------- #
#
# The matrix that matters in practice: does a given min_test_date combined with a
# given seat state actually produce (or withhold) a message? These mirror runs
# made against the live listing.


def listing(*subs):
    """A container holding the given sub-activities, as the real search returns."""

    class Listing:
        def search(self):
            return [dict(CONTAINER, num_of_sub_activities=len(subs))]

        def subs(self, parent_id):
            return [dict(x) for x in subs]

    return Listing()


def sitting(date, status="", enrolled=1, capacity=6, number="SCTCF-X", sid=900001):
    return dict(
        FIXTURES["OPEN"],
        id=sid,
        number=number,
        name="E-TCF CANADA - 4 modules",
        parent_activity=False,
        num_of_sub_activities=0,
        date_range_start=date,
        date_range=date,
        total_open=capacity,
        already_enrolled=enrolled,
        urgent_message={"status_description": status},
    )


def alerts_for(client, cutoff, state=None):
    cfg = dict(CFG, min_test_date=cutoff)
    found = check.collect(client, cfg)
    got, next_state = check.decide(found, state or {"sessions": {}}, cfg, NOW)
    check.mark_delivered(next_state, got, NOW)  # these tests assume delivery worked
    return found, got, next_state


def test_cutoff_on_the_exact_session_date_still_alerts():
    found, got, _ = alerts_for(listing(sitting("2026-09-21")), "2026-09-21")
    assert len(found) == 1 and [r for _, r in got] == ["new"]


def test_cutoff_one_day_past_the_session_says_nothing():
    found, got, _ = alerts_for(listing(sitting("2026-09-21")), "2026-09-22")
    assert found == [] and got == []


def test_cutoff_in_the_past_includes_everything_available():
    client = listing(sitting("2026-09-21", sid=1, number="A"), sitting("2026-11-02", sid=2, number="B"))
    found, got, _ = alerts_for(client, "2020-01-01")
    assert len(found) == 2 and len(got) == 2


def test_future_window_holding_only_taken_sessions_stays_silent():
    # Sessions exist at/after the cutoff, but every one is unbookable: tracked so a
    # later opening is spotted, yet nothing is sent now.
    client = listing(
        sitting("2026-12-15", status="Full", enrolled=6, sid=1, number="A"),
        sitting("2026-12-17", status="Full", enrolled=6, sid=2, number="B"),
        sitting("2026-12-18", status="Closed", enrolled=0, sid=3, number="C"),
    )
    found, got, next_state = alerts_for(client, "2026-12-15")
    assert len(found) == 3, "they must still be tracked"
    assert got == [], "nothing bookable means nothing sent"
    assert all(entry["available"] is False for entry in next_state.values())


def test_taken_then_open_fires_exactly_one_reopened_alert():
    taken = listing(sitting("2026-09-21", status="Full", enrolled=6))
    _, got, state = alerts_for(taken, "2026-09-14")
    assert got == []

    opened = listing(sitting("2026-09-21", status="", enrolled=2))
    _, got, state = alerts_for(opened, "2026-09-14", state={"sessions": state})
    assert [r for _, r in got] == ["reopened"]

    # and the very next poll, still open, must stay quiet
    _, got, _ = alerts_for(opened, "2026-09-14", state={"sessions": state})
    assert got == []


def test_raising_the_cutoff_drops_a_session_from_tracking():
    client = listing(sitting("2026-09-21"))
    _, _, state = alerts_for(client, "2026-09-14")
    assert state, "tracked while in window"
    _, got, state = alerts_for(client, "2026-10-01", state={"sessions": state})
    assert got == [] and state == {}, "out of window means untracked and silent"


# ----------------- the first line is the lock-screen preview ---------------- #


def test_heading_names_the_course_and_the_date():
    first = check.format_alerts([(s("OPEN"), "reopened")]).split("\n")[0]
    assert "Seat open" in first
    assert s("OPEN").name in first
    assert s("OPEN").date_label in first


def test_single_opening_does_not_repeat_the_course_name():
    # Counting raw occurrences would be wrong: a course name like "A1.1" is a
    # substring of its own session code "SC227A1.1LW6SP6". Check the body has no
    # standalone bold name line instead.
    session = s("OPEN")
    body = check.format_alerts([(session, "reopened")]).split("\n", 1)[1]
    assert "<b>%s</b>" % session.name not in body


def test_mixed_courses_do_repeat_each_name_in_its_block():
    a = check.Session(dict(sitting("2026-09-21", number="A", sid=1), name="E-TCF CANADA - 4 modules"))
    b = check.Session(dict(sitting("2026-10-05", number="B", sid=2), name="E-TCF CANADA - 2 modules"))
    text = check.format_alerts([(a, "new"), (b, "new")])
    body = text.split("\n", 1)[1]
    assert "<b>%s</b>" % a.name in body and "<b>%s</b>" % b.name in body
    assert "2 courses" in text.split("\n")[0]


def test_two_sittings_on_one_date_are_counted_in_the_heading():
    a = check.Session(sitting("2026-09-21", number="A", sid=1))
    b = check.Session(sitting("2026-09-21", number="B", sid=2))
    first = check.format_alerts([(a, "new"), (b, "new")]).split("\n")[0]
    assert "2 sittings" in first
    assert "2026-09-21" in first


def test_several_dates_collapse_to_a_count_in_the_heading():
    a = check.Session(sitting("2026-09-21", number="A", sid=1))
    b = check.Session(sitting("2026-10-05", number="B", sid=2))
    c = check.Session(sitting("2026-11-02", number="C", sid=3))
    first = check.format_alerts([(a, "new"), (b, "new"), (c, "new")]).split("\n")[0]
    assert "2026-09-21" in first and "+2 more dates" in first


def test_undated_heading_says_tbc_not_the_placeholder_sentence():
    first = check.format_alerts([(s("Starting soon"), "new")]).split("\n")[0]
    assert "date TBC" in first
    assert "Select course" not in first


def test_each_session_still_carries_its_own_date_line():
    a = check.Session(sitting("2026-09-21", number="AAA", sid=1))
    b = check.Session(sitting("2026-10-05", number="BBB", sid=2))
    text = check.format_alerts([(a, "new"), (b, "new")])
    assert "AAA" in text and "BBB" in text
    assert text.count("📅") == 2


# ------------------- a broken delivery channel must be loud ----------------- #


def test_supergroup_migration_is_reported_with_the_new_id(monkeypatch):
    import urllib.error

    body = json.dumps({
        "ok": False, "error_code": 400,
        "description": "Bad Request: group chat was upgraded to a supergroup chat",
        "parameters": {"migrate_to_chat_id": -1001234567890},
    }).encode()

    def raise_http(*a, **k):
        raise urllib.error.HTTPError("url", 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(check.urllib.request, "urlopen", raise_http)
    try:
        check.telegram_send("token", "-123", "hi")
    except RuntimeError as exc:
        assert "-1001234567890" in str(exc)
        assert "TELEGRAM_CHAT_ID" in str(exc)
    else:
        raise AssertionError("a migrated group must raise")


def test_undeliverable_alert_fails_loudly_and_keeps_state_unsaved(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path)
    before = state.read_text()
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [s("OPEN")])
    monkeypatch.setattr(
        check, "telegram_send",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("chat not found")),
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-123")

    assert check.main(argv) == 1, "a dead channel must turn the run red"
    assert state.read_text() == before, "unsent alerts must be retried, not recorded"


def test_undelivered_alerts_are_not_recorded_as_sent(tmp_path, monkeypatch):
    # Regression: a run with no credentials stamped last_alert anyway, so the next
    # run treated the alert as already sent and the opening was never announced.
    argv, state = _paths(tmp_path)
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [s("OPEN")])
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert check.main(argv) == 0

    saved = json.loads(state.read_text())
    entry = saved["sessions"][str(FIXTURES["OPEN"]["id"])]
    assert entry["available"] is True, "availability is still tracked"
    assert entry["last_alert"] is None, "an unsent alert must not look sent"

    # With credentials present it now actually fires.
    sent = []
    monkeypatch.setattr(check, "telegram_send", lambda t, c, text, **kw: sent.append(text))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    assert check.main(argv) == 0
    assert len(sent) == 1 and "Seat open" in sent[0] or "New session" in sent[0]
    assert json.loads(state.read_text())["sessions"][str(FIXTURES["OPEN"]["id"])]["last_alert"]


def test_unsent_heartbeat_is_not_marked_done(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path, heartbeat_interval_hours=0)
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [])
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    check.main(argv)
    assert json.loads(state.read_text())["last_heartbeat_at"] is None


def test_an_unchanged_world_produces_an_unchanged_state_file(tmp_path, monkeypatch):
    # The workflow commits state.json whenever it differs, so two consecutive
    # quiet runs must produce byte-identical files or the repo fills with noise.
    argv, state = _paths(tmp_path)
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [])
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    monkeypatch.setattr(check, "telegram_send", lambda *a, **k: None)

    assert check.main(argv) == 0
    first = state.read_text()
    assert check.main(argv) == 0
    assert state.read_text() == first, "a quiet run must not dirty state.json"


# -------------- the same course appears as SEVERAL containers ---------------- #
#
# Live on the site: two separate container rows both named "E-TCF CANADA -
# 4 modules", one holding the Oakville sittings and one holding Mississauga.
# Stopping at the first match would silently hide a whole location.


def test_every_matching_container_is_expanded_not_just_the_first():
    oakville = sitting("2026-09-21", number="SCTCFC210926-OV", sid=129937)
    oakville2 = sitting("2026-09-21", number="SCTCFC210926.2-OV", sid=129938)
    mississauga = sitting("2026-09-23", number="SCTCFC230926-MS", sid=125171, capacity=14, enrolled=12)

    class TwoContainers:
        def search(self):
            return [
                dict(CONTAINER, id=125170, num_of_sub_activities=1),
                dict(CONTAINER, id=129936, num_of_sub_activities=2),
            ]

        def subs(self, parent_id):
            return {125170: [mississauga], 129936: [oakville, oakville2]}[parent_id]

    got = check.collect(TwoContainers(), dict(CFG, min_test_date="2000-01-01"))
    assert [x.number for x in got] == [
        "SCTCFC210926-OV", "SCTCFC210926.2-OV", "SCTCFC230926-MS",
    ], "all three sittings, ordered by date, across both containers"


def test_alerts_span_containers_in_one_message():
    a = check.Session(sitting("2026-09-21", number="OAK", sid=1))
    b = check.Session(sitting("2026-09-23", number="MIS", sid=2))
    alerts, next_state = check.decide([a, b], {"sessions": {}}, CFG, NOW)
    assert len(alerts) == 2
    text = check.format_alerts(alerts)
    assert "OAK" in text and "MIS" in text
    assert text.count("🎟") == 2, "one combined message, not one per container"
    assert "+1 more date" in text.split("\n")[0], "heading summarises both dates"


# ------------------- two runners, one Telegram group ------------------------ #


def test_heartbeat_names_the_runner():
    text = check.format_heartbeat([], dict(CFG, label="TCF watcher (Mac)"))
    assert "TCF watcher (Mac) is alive" in text


def test_label_falls_back_when_unset():
    assert "TCF watcher is alive" in check.format_heartbeat([], dict(CFG, label=None))


def test_env_overrides_label_and_heartbeat_interval(tmp_path, monkeypatch):
    argv, _ = _paths(tmp_path, heartbeat_interval_hours=999)
    sent = []
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [])
    monkeypatch.setattr(check, "telegram_send", lambda t, c, text, **kw: sent.append(text))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    monkeypatch.setenv("WATCHER_LABEL", "TCF watcher (cloud)")
    monkeypatch.setenv("HEARTBEAT_INTERVAL_HOURS", "0")   # always due, overriding 999

    assert check.main(argv) == 0
    assert any("TCF watcher (cloud) is alive" in t for t in sent), sent


def test_heartbeat_fires_on_elapsed_time_not_time_of_day(tmp_path, monkeypatch):
    # Regression: the old rule was "UTC hour >= 13", which on a laptop asleep
    # through 06:00-16:59 local never fired at all, however well the watcher ran.
    argv, state = _paths(tmp_path, heartbeat_interval_hours=24)
    sent = []
    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [])
    monkeypatch.setattr(check, "telegram_send", lambda t, c, text, **kw: sent.append(text))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")

    check.main(argv)                       # never sent before -> fires
    assert len(sent) == 1
    check.main(argv)                       # 24h not elapsed -> quiet
    assert len(sent) == 1

    saved = json.loads(state.read_text())
    saved["last_heartbeat_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    state.write_text(json.dumps(saved))
    check.main(argv)                       # 25h elapsed -> fires again
    assert len(sent) == 2


# ------------- a big batch must fit Telegram, and progress must stick -------- #
#
# 27 Nov 2026: eighty sittings opened at once. The single combined alert came to
# 10,120 visible characters and 162 links/tags against Telegram's 4096 and 100,
# was rejected on every run for a day, and because nothing was saved after a
# failed send the Mac announced "recovered" every three minutes meanwhile.


def _eighty():
    return [
        check.Session(sitting("2027-01-%02d" % (1 + i % 28), number="SCTCF-%03d" % i, sid=5000 + i))
        for i in range(80)
    ]


def _send_env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")


def test_a_big_batch_is_split_into_messages_telegram_accepts():
    alerts = [(session, "new") for session in _eighty()]
    assert not check.fits_one_message(check.format_alerts(alerts)), "the bug's precondition"

    messages = check.alert_messages(alerts)
    assert len(messages) > 1
    for text, _batch in messages:
        assert check.fits_one_message(text)
    carried = [session.id for _text, batch in messages for session, _reason in batch]
    assert sorted(carried) == sorted(session.id for session, _ in alerts), "each exactly once"
    for text, batch in messages:
        for session, _reason in batch:
            assert session.number in text and session.url in text.replace("&amp;", "&")


def test_a_small_batch_is_still_one_detailed_message():
    alerts = [(s("OPEN"), "new"), (s("Starting soon"), "new")]
    messages = check.alert_messages(alerts)
    assert len(messages) == 1
    assert messages[0][0] == check.format_alerts(alerts)


def test_recovery_is_announced_once_even_when_the_alert_cannot_be_sent(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path)
    state.write_text(json.dumps(dict(check.empty_state(), consecutive_failures=17, failure_alerted=True)))
    sent = []

    def recovered_only(token, chat_id, text, **kw):
        if "recovered" not in text:
            raise RuntimeError("telegram HTTP 400: message is too long")
        sent.append(text)

    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: [s("OPEN")])
    monkeypatch.setattr(check, "telegram_send", recovered_only)
    _send_env(monkeypatch)

    assert check.main(argv) == 1, "an undelivered alert still turns the run red"
    assert check.main(argv) == 1
    assert check.main(argv) == 1
    assert len(sent) == 1, "recovered must not repeat on every run"
    saved = json.loads(state.read_text())
    assert saved["failure_alerted"] is False and saved["consecutive_failures"] == 0
    assert str(FIXTURES["OPEN"]["id"]) not in saved["sessions"], "the unsent alert stays owed"


def test_only_the_unsent_part_of_a_batch_is_retried(tmp_path, monkeypatch):
    argv, state = _paths(tmp_path, heartbeat_interval_hours=999999)
    saved = check.empty_state()
    saved["last_heartbeat_at"] = datetime.now(timezone.utc).isoformat()
    state.write_text(json.dumps(saved))
    sessions = _eighty()
    sent, allow = [], [1]

    def flaky(token, chat_id, text, **kw):
        if len(sent) >= allow[0]:
            raise RuntimeError("The read operation timed out")
        sent.append(text)

    monkeypatch.setattr(check, "fetch_with_retry", lambda cfg, attempts=3: sessions)
    monkeypatch.setattr(check, "telegram_send", flaky)
    _send_env(monkeypatch)

    assert check.main(argv) == 1               # first message lands, the rest fail
    assert len(sent) == 1
    stamped = [k for k, v in json.loads(state.read_text())["sessions"].items() if v["last_alert"]]
    assert 0 < len(stamped) < 80

    allow[0] = 10 ** 6
    assert check.main(argv) == 0               # channel back: only the remainder goes
    numbers = [n for text in sent for n in re.findall(r"SCTCF-\d{3}", text)]
    assert sorted(numbers) == sorted(session.number for session in sessions), "none twice, none lost"

    count = len(sent)
    assert check.main(argv) == 0               # and then it is quiet
    assert len(sent) == count


def test_heartbeat_is_one_line_however_many_sessions():
    text = check.format_heartbeat(_eighty(), CFG)
    assert "\n" not in text and "SCTCF-" not in text, "a count, never a list"
    assert "80 sessions listed, 80 with seats open" in text
    assert "no sessions listed" in check.format_heartbeat([], CFG)
