"""The hourly station survey (station_survey.py; server.run_survey)."""
import json
import threading
import time

import pytest

import host_config
import server
import station_survey
import tuner_pool
from test_tuner_b import tuner_b  # noqa: F401 - this server as viviserv2 runs it

NOW = 1_796_076_000.0     # 2026-11-30 17:20 EST, an hour's slot


# -- the schedule and the tuner ------------------------------------------------------------

def test_the_sweep_is_at_twenty_past_each_hour():
    hour = NOW - NOW % 3600
    assert station_survey.next_slot(hour + 5 * 60) == hour + 20 * 60
    assert station_survey.next_slot(hour + 20 * 60) == hour + 3600 + 20 * 60
    assert station_survey.next_slot(hour + 50 * 60) == hour + 3600 + 20 * 60


def tuner(lane, **state):
    return {"lane": lane, "primary": lane == "digital", "unknown": False, "locked": None,
            "tuning": False, "busy": None, "running": False, "fetched_at": None, "started_at": None,
            **state}


def test_a_stopped_tuner_b_is_swept_before_tuner_a():
    tuners = [tuner("digital", running=True, started_at=NOW - 3600), tuner("digital-b")]
    assert station_survey.choose_lane(tuners, NOW) == ("digital-b", None)


def test_tuner_a_is_swept_when_nobody_watches_it_and_tuner_b_is_watched():
    tuners = [tuner("digital", running=True, fetched_at=NOW - 600),
              tuner("digital-b", running=True, fetched_at=NOW - 4)]
    assert station_survey.choose_lane(tuners, NOW) == ("digital", None)


def test_with_both_tuners_watched_or_held_the_sweep_waits_and_says_why():
    watched = [tuner("digital", running=True, fetched_at=NOW - 3),
               tuner("digital-b", running=True, fetched_at=NOW - 30)]
    assert station_survey.choose_lane(watched, NOW) == (
        None, "digital is being watched; digital-b is being watched")
    held = [tuner("digital", locked="VCR"), tuner("digital-b", unknown=True)]
    assert station_survey.choose_lane(held, NOW) == (
        None, "digital is locked by VCR; digital-b is not answering")
    # A band scan or a guide read on tuner A, a tune under way on tuner B.
    busy = [tuner("digital", busy="Guide refresh in progress"), tuner("digital-b", tuning=True)]
    assert station_survey.choose_lane(busy, NOW) == (
        None, "digital: guide refresh in progress; digital-b is tuning")


def test_a_tuner_just_started_counts_as_watched_until_it_is_fetched():
    tuners = [tuner("digital", running=True, started_at=NOW - 10)]
    assert station_survey.choose_lane(tuners, NOW)[0] is None
    tuners = [tuner("digital", running=True, started_at=NOW - 10, fetched_at=None)]
    assert station_survey.choose_lane(tuners, NOW + station_survey.WATCHED_SECONDS)[0] == "digital"


# -- what a sweep keeps ----------------------------------------------------------------------

WILX = {"rf_channel": 29, "locked": True, "tsid": 2389, "signal_percent": 61.0, "snr_db": 21.4,
        "virtual_channels": [{"number": "29.1", "name": "WILX-DT", "tsid": 2389},
                             {"number": "29.2", "name": "MeTV", "tsid": 2389}]}
WILX_DWELL = {"rf_channel": 29, "locked": True, "lock_ratio": 0.85, "uncorrected_blocks": 12,
              "snr_db_range": {"min": 17.9, "max": 22.0, "mean": 20.3},
              "signal_percent_range": {"min": 55.0, "max": 63.1, "mean": 60.2}}


def test_a_locked_channel_keeps_its_names_and_its_dwell():
    record = station_survey.channel_record(WILX, WILX_DWELL)
    assert record == {
        "rf": 29, "locked": True, "tsid": 2389, "lock_ratio": 0.85,
        "signal_percent": {"min": 55.0, "max": 63.1, "mean": 60.2},
        "snr_db": {"min": 17.9, "max": 22.0, "mean": 20.3}, "uncorrected_blocks": 12,
        "names": [{"number": "29.1", "name": "WILX-DT"}, {"number": "29.2", "name": "MeTV"}]}


def test_an_empty_channel_keeps_only_its_reading_and_a_missing_counter_is_none():
    assert station_survey.channel_record({"rf_channel": 22, "locked": False, "signal_percent": 8.5,
                                          "snr_db": None}) == {"rf": 22, "locked": False, "signal_percent": 8.5}
    # viviserv2's lgdt3306a with no lock: a reading that says nothing.
    assert station_survey.channel_record({"rf_channel": 2, "locked": False, "signal_percent": 100.0,
                                          "snr_db": 455.7}) == {"rf": 2, "locked": False}
    record = station_survey.channel_record(
        {**WILX, "uncorrected_blocks": station_survey.NOT_SUPPORTED, "lock_ratio": 1.0})
    assert record["uncorrected_blocks"] is None and record["lock_ratio"] == 1.0
    assert record["snr_db"] == {"min": 21.4, "max": 21.4, "mean": 21.4}


def sweep(at, *channels, complete=True):
    return station_survey.survey_record("viviserv2", "lansing", "digital-b", at, at + 150, channels,
                                        [c["rf"] for c in channels], "scheduled",
                                        None if complete else "its tuner was asked for")


def test_the_log_keeps_a_file_a_month_and_reads_back_a_window(tmp_path):
    log = station_survey.SurveyLog(tmp_path / "survey", clock=lambda: NOW)
    october = NOW - 40 * 86400
    for at in (october, NOW - 7200, NOW - 3600):
        log.append(sweep(at, {"rf": 29, "locked": True}))
    assert sorted(path.name for path in (tmp_path / "survey").iterdir()) == ["2026-10.jsonl", "2026-11.jsonl"]
    with open(tmp_path / "survey" / "2026-11.jsonl", "a") as handle:
        handle.write('{"started_at": 17960')          # torn by a crash
    assert [record["started_at"] for record in log.read(NOW - 86400)] == [round(NOW - 7200), round(NOW - 3600)]
    assert len(log.read(october - 1)) == 3


def test_the_summary_says_how_often_and_how_well_each_station_came_in():
    locked = {"rf": 30, "locked": True, "tsid": 2307, "lock_ratio": 1.0,
              "snr_db": {"min": 24.0, "max": 26.0, "mean": 25.0},
              "names": [{"number": "5.1", "name": "WNEM-HD"}]}
    shaky = {**locked, "lock_ratio": 0.6, "snr_db": {"min": 15.0, "max": 20.0, "mean": 17.0}}
    wlla = {"rf": 22, "locked": True, "tsid": 1517, "lock_ratio": 0.4,
            "snr_db": {"min": 15.2, "max": 16.0, "mean": 15.5}, "names": []}
    surveys = [sweep(NOW, locked, {"rf": 22, "locked": False}),
               sweep(NOW + 3600, shaky, wlla),
               sweep(NOW + 7200, locked, {"rf": 22, "locked": False}),
               sweep(NOW + 10800, {"rf": 30, "locked": False}, complete=False)]
    wnem, dx = station_survey.summarize(surveys, in_plan=[30])
    assert wnem["rf"] == 30 and (wnem["scanned"], wnem["locked"]) == (4, 3)
    assert wnem["lock_share"] == 0.75 and wnem["steady_share"] == 0.667
    assert wnem["snr_db"] == {"min": 15.0, "max": 26.0, "mean": 22.3}
    assert wnem["names"] == [{"number": "5.1", "name": "WNEM-HD"}] and wnem["in_plan"]
    assert dx["rf"] == 22 and dx["lock_share"] == 0.333 and dx["tsid"] == 1517
    assert dx["first_locked_at"] == dx["last_locked_at"] == round(NOW + 3600)
    # Heard without a VCT read, it keeps no names; and the plan does not have it.
    assert dx["names"] == [] and not dx["in_plan"]


# -- the server's sweep ------------------------------------------------------------------------

class Feed:
    """The feed as the survey uses it: two tuners, one scan at a time."""

    def __init__(self, states, heard, on_scan=None):
        self.states, self.heard, self.on_scan = states, heard, on_scan
        self.scans, self.stopped = [], []

    def lane(self, lane):
        return {**server.new_lane_state(), "running": False, "unknown": False, "fetched_at": None,
                **self.states.get(lane, {})}

    def stop(self, lane):
        self.stopped.append(lane)
        self.states[lane] = {**self.states.get(lane, {}), "running": False}

    def scan_channel(self, device, rf, **options):
        self.scans.append((device, rf, options.get("dwell", 0.0)))
        if self.on_scan:
            self.on_scan(rf)
        if rf in self.heard:
            return {**self.heard[rf], "rf_channel": rf}
        return {"rf_channel": rf, "locked": False, "signal_percent": 3.0}


@pytest.fixture
def survey(tuner_b, monkeypatch, tmp_path):  # noqa: F811 - the fixture above
    monkeypatch.setattr(server, "SURVEY_LOG", station_survey.SurveyLog(tmp_path / "survey"))
    monkeypatch.setattr(server, "survey_status", dict(server.survey_status))
    monkeypatch.setattr(server, "survey_lane", None)
    monkeypatch.setattr(server, "survey_abort", threading.Event())
    monkeypatch.setattr(server, "always_on_wakeup", threading.Event())
    monkeypatch.setattr(server, "ALWAYS_ON", True)
    monkeypatch.setattr(server, "active_lock", lambda lane, now=None: None)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    return tmp_path


def test_a_sweep_on_idle_tuner_b_leaves_tuner_a_playing(survey, monkeypatch):
    feed = Feed({"digital": {"running": True, "fetched_at": time.time()}},
                {29: {**WILX, "lock_ratio": 1.0}})
    monkeypatch.setattr(server, "feed_client", feed)
    assert server.run_survey("test", (28, 29, 30)) == []
    assert feed.stopped == [] and not server.always_on_wakeup.is_set()
    assert feed.scans == [("digital-b", 28, 0.0), ("digital-b", 29, 0.0),
                          ("digital-b", 29, station_survey.DWELL_SECONDS), ("digital-b", 30, 0.0)]
    [record] = server.SURVEY_LOG.read(0)
    assert record["lane"] == "digital-b" and record["complete"] and record["planned"] == [28, 29, 30]
    assert [c["rf"] for c in record["channels"] if c["locked"]] == [29]
    assert server.survey_lane is None and server.survey_status["last_complete"] is True


def test_with_tuner_b_watched_the_sweep_takes_unwatched_tuner_a_and_gives_it_back(survey, monkeypatch):
    during = []
    feed = Feed({"digital": {"running": True, "fetched_at": time.time() - 900},
                 "digital-b": {"running": True, "fetched_at": time.time() - 2}}, {},
                on_scan=lambda rf: during.append(server.busy_reason()))
    monkeypatch.setattr(server, "feed_client", feed)
    assert server.run_survey("test", (2, 3)) == []
    assert feed.stopped == ["digital"] and {scan[0] for scan in feed.scans} == {"digital"}
    # The always-on keeper waited it out, and was woken to put the channel back.
    assert during == ["Station survey in progress"] * 2
    assert server.busy_reason() is None and server.always_on_wakeup.is_set()


def test_with_both_tuners_watched_nothing_is_tuned_and_the_status_says_why(survey, monkeypatch):
    feed = Feed({"digital": {"running": True, "fetched_at": time.time()},
                 "digital-b": {"running": True, "fetched_at": time.time()}}, {})
    monkeypatch.setattr(server, "feed_client", feed)
    assert server.run_survey("test", (2, 3)) == [2, 3]
    assert feed.scans == [] and feed.stopped == [] and server.SURVEY_LOG.read(0) == []
    assert server.survey_status["last_skip_reason"] == "digital is being watched; digital-b is being watched"
    payload, status = server.api_v1_survey_run()
    assert status == 409 and "being watched" in payload["error"]["message"]


def test_a_sweep_asked_for_its_tuner_stops_and_keeps_what_it_heard(survey, monkeypatch):
    feed = Feed({}, {}, on_scan=lambda rf: rf == 3 and server.survey_abort.set())
    monkeypatch.setattr(server, "feed_client", feed)
    assert server.run_survey("test", (2, 3, 4, 5)) == [4, 5]
    [record] = server.SURVEY_LOG.read(0)
    assert not record["complete"] and record["stopped"] == "its tuner was asked for"
    assert [c["rf"] for c in record["channels"]] == [2, 3]


def test_a_tune_takes_the_tuner_back_from_the_survey(survey, monkeypatch):
    monkeypatch.setattr(server, "survey_lane", "digital-b")
    released = threading.Event()

    def survey_lets_go():
        server.survey_abort.wait(5)
        monkeypatch.setattr(server, "survey_lane", None)
        released.set()

    # A survey on another tuner is left alone.
    server.preempt_survey("digital", timeout=0.2)
    assert not server.survey_abort.is_set()
    thread = threading.Thread(target=survey_lets_go)
    thread.start()
    server.preempt_survey("digital-b", timeout=5)
    thread.join(5)
    assert released.is_set() and server.survey_lane is None


def test_the_pool_takes_the_surveyed_tuner_last():
    channel = {"id": "lansing/wilx_dt_29_1", "rf_channel": 29, "market": "lansing"}

    def pooled(lane, surveying, active):
        return {"id": f"viviserv2:{lane}", "lane": lane, "local": True, "kind": "digital",
                "market": "lansing", "available": True, "surveying": surveying, "lock": None,
                "rf_channels": [29], "selection": None, "stream": {"active": active}}

    a, b = pooled("digital", False, True), pooled("digital-b", True, False)
    assert tuner_pool.choose([b, a], channel) == (a, "retune")
    assert tuner_pool.choose([b], channel) == (b, "idle")


def test_the_survey_api_summarises_the_log(survey, monkeypatch):
    for at in (time.time() - 7200, time.time() - 3600):
        server.SURVEY_LOG.append(sweep(at, {"rf": 29, "locked": True, "tsid": 2389, "lock_ratio": 1.0,
                                            "snr_db": {"min": 20, "max": 22, "mean": 21.0},
                                            "names": [{"number": "29.1", "name": "WILX-DT"}]}))
    payload, status = server.api_v1_survey(days=1)
    assert status == 200 and payload["surveys"] == 2 and "history" not in payload
    [wilx] = payload["stations"]
    assert wilx["names"][0]["name"] == "WILX-DT" and wilx["lock_share"] == 1.0
    assert payload["latest"]["started_at"] == payload["last_at"]
    assert len(server.api_v1_survey(days=1, history=True)[0]["history"]) == 2
    assert json.dumps(payload)


# -- the setting -----------------------------------------------------------------------------

@pytest.mark.parametrize("hostname, environ, expected", [
    ("viviserv", {}, "off"),
    ("viviserv2", {}, "on"),
    ("viviserv2", {"TV_THING_SURVEY": "0"}, "off"),
    ("viviserv", {"TV_THING_SURVEY": "on"}, "on"),
])
def test_the_survey_is_on_by_default_on_a_second_node(tmp_path, hostname, environ, expected):
    host = host_config.Host(environ=environ, path=tmp_path / "host.json", hostname=hostname)
    assert host.value("survey") == expected
