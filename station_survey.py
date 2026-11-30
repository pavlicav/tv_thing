"""The station survey: what this node's antenna gets, hour by hour.

A rescan answers "what can this antenna play?" once, and rewrites the plan with its answer. The
survey asks again every hour and only writes it down: each RF channel's lock, signal and SNR, and
the station heard there (its TSID and PSIP names), one line per sweep in
``state/survey/<YYYY-MM>.jsonl``. Over days that is each station's reception: how often a distant
one comes through (a DX catch, such as viviserv2's WLLA 64.1 from Kalamazoo on RF 22) and how
steady a near one is (WNEM 5.1 on RF 30, which drops out now and then). It is data for a map or
a dashboard (GET /api/v1/survey), and the plan never changes under the viewers because of it.

The sweep takes a tuner nobody is using (choose_lane): tuner B while it is stopped, else a
running tuner nobody has fetched a segment of for WATCHED_SECONDS (five minutes), never a locked one (a
recording, VizelVision). Tuner A is always on, so taking it stops its stream for the sweep, and
the always-on keeper starts it again after. A sweep gives its tuner back to anyone who asks for
it, between one RF channel and the next (server.preempt_survey). When every tuner is watched or
locked, the hour's sweep tries again every RETRY_SECONDS, from the RF channel it stopped at,
until the next hour's slot.

An RF channel that locks is tuned twice: once for its PSIP (the VCT: names, numbers, TSID), then
for DWELL_SECONDS of samples, whose lock ratio and SNR spread tell a fading DX catch from a
solid local. One that does not lock is tuned once.

Control is the only writer of the survey files (INVARIANTS.md).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

INTERVAL_SECONDS = 3600
# Past the hour: clear of the :00 and :30 that recordings and the 03:00 and 15:00 guide reads
# start on. A sweep of RF 2-36 takes two to three minutes.
SLOT_MINUTE = 20
RETRY_SECONDS = 600
# A tuner whose stream a player fetched this recently is being watched. Players fetch a
# segment every few seconds, the relay to the peer too; a stream stuck buffering gets no
# fetches while its viewer waits on it. So this is the pool's own idea of unwatched, the wait
# before it stops an idle tuner B (server.EXTRA_TUNER_IDLE_SECONDS): the survey never takes a
# tuner TV Thing would still keep running for its viewer.
WATCHED_SECONDS = 300
# How long a tune asking for the survey's tuner waits for it: one RF channel's scan, at most
# LOCK_TIMEOUT + a weak station's VCT and PAT/PMT reads (VCT_TIMEOUT twice).
PREEMPT_SECONDS = 12.0
LOCK_TIMEOUT = 2.5
VCT_TIMEOUT = 3.0
DWELL_SECONDS = 4.0
# A driver without a counter answers all ones (viviserv2's lgdt3306a, for BER).
NOT_SUPPORTED = 0xFFFFFFFF
# 8VSB needs about 15 dB and a strong local reads 30-something. With no lock, viviserv2's
# lgdt3306a answers 455.7 dB and 100% signal (its first sweep, RF 2, 2026-11-30): a reading
# above this says nothing, and an unlocked channel's is left out.
PLAUSIBLE_SNR_DB = 50.0


def next_slot(now, minute=SLOT_MINUTE, interval=INTERVAL_SECONDS):
    """The next sweep's start (unix time): ``minute`` past the hour, after ``now``. Every zone
    this runs in is a whole number of hours off UTC, so the hour is the local one."""
    slot = now - now % interval + minute * 60
    return slot if slot > now else slot + interval


def choose_lane(tuners, now, watched_seconds=WATCHED_SECONDS):
    """``(lane, None)``: the tuner to sweep on; or ``(None, why not)``.

    ``tuners``: one dict per digital lane, ``{lane, primary, unknown, locked, tuning, busy,
    running, fetched_at, started_at}``, where ``busy`` is something else holding its front-end
    (a band scan or a guide read on tuner A). A stopped tuner first, then tuner B before tuner A
    (tuner A is the guide's, the VCR's and the always-on channel's)."""
    reasons = []
    free = []
    for tuner in tuners:
        lane = tuner["lane"]
        if tuner.get("unknown"):
            reasons.append(f"{lane} is not answering")
        elif tuner.get("locked"):
            reasons.append(f"{lane} is locked by {tuner['locked']}")
        elif tuner.get("tuning"):
            reasons.append(f"{lane} is tuning")
        elif tuner.get("busy"):
            reasons.append(f"{lane}: {tuner['busy'][0].lower()}{tuner['busy'][1:]}")
        elif tuner.get("running") and watched(tuner, now, watched_seconds):
            reasons.append(f"{lane} is being watched")
        else:
            free.append(tuner)
    if not free:
        return None, "; ".join(reasons) or "this node has no digital tuner"
    free.sort(key=lambda tuner: (bool(tuner.get("running")), bool(tuner.get("primary"))))
    return free[0]["lane"], None


def watched(tuner, now, watched_seconds=WATCHED_SECONDS):
    """Whether a running tuner's stream was fetched (or, never fetched, started) lately."""
    seen = tuner.get("fetched_at") or tuner.get("started_at")
    return seen is not None and now - seen < watched_seconds


def _spread(sample, key):
    """``{min, max, mean}`` of a sampled value: a dwell's range, else its one reading."""
    measured = sample.get(f"{key}_range")
    if isinstance(measured, dict):
        return {name: measured.get(name) for name in ("min", "max", "mean")}
    value = sample.get(key)
    return None if value is None else {"min": value, "max": value, "mean": value}


def channel_record(first, dwell=None):
    """One RF channel of a sweep, compact: ``first`` is its scan (atsc_scan.scan_channel's
    shape, with the VCT), ``dwell`` its second scan's samples when it locked."""
    rf = int(first["rf_channel"])
    if not first.get("locked"):
        record = {"rf": rf, "locked": False}
        snr = first.get("snr_db")
        if snr is not None and not 0 <= snr <= PLAUSIBLE_SNR_DB:
            return record
        for key in ("signal_percent", "snr_db"):
            if first.get(key) is not None:
                record[key] = first[key]
        return record
    sample = dwell if dwell is not None else first
    blocks = sample.get("uncorrected_blocks")
    record = {
        "rf": rf, "locked": True, "tsid": first.get("tsid"),
        # Of the dwell's samples, the share that held lock: 1.0 for a solid station.
        "lock_ratio": sample.get("lock_ratio"),
        "signal_percent": _spread(sample, "signal_percent"),
        "snr_db": _spread(sample, "snr_db"),
        "uncorrected_blocks": None if blocks in (None, NOT_SUPPORTED) else blocks,
        "names": [{"number": item.get("number"), "name": item.get("name")}
                  for item in first.get("virtual_channels") or ()],
    }
    if first.get("vct_error"):
        record["vct_error"] = first["vct_error"]
    return record


def survey_record(node, market, lane, started_at, finished_at, channels, planned, reason,
                  stopped=None):
    """One sweep as it is stored. ``planned``: the RF channels it set out to scan; ``stopped``:
    why it ended before scanning them all (None when it did)."""
    return {
        "node": node, "market": market, "lane": lane, "reason": reason,
        "started_at": round(started_at), "elapsed_seconds": round(finished_at - started_at, 1),
        "planned": list(planned), "complete": stopped is None, "stopped": stopped,
        "channels": list(channels),
    }


class SurveyLog:
    """The sweeps, one JSON line each, a file a month. Thread-safe; control is the only
    writer."""

    def __init__(self, folder, clock=time.time):
        self.folder = Path(folder)
        self.clock = clock
        self._lock = threading.Lock()

    def _file(self, when):
        return self.folder / (time.strftime("%Y-%m", time.localtime(when)) + ".jsonl")

    def append(self, record):
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with self._lock:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self._file(record["started_at"]), "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def read(self, since):
        """Every sweep started at or after ``since``, oldest first. A torn or foreign line is
        skipped."""
        names = {self._file(when).name for when in _months(since, self.clock())}
        records = []
        with self._lock:
            for path in sorted(self.folder.glob("*.jsonl")):
                if path.name not in names:
                    continue
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except OSError:
                    continue
                for line in lines:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get("started_at", 0) >= since:
                        records.append(record)
        records.sort(key=lambda record: record["started_at"])
        return records


def _months(since, until):
    """A time in each calendar month from ``since`` to ``until``."""
    when, seen = since, []
    while True:
        seen.append(when)
        year, month = time.localtime(when)[:2]
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        when = time.mktime((year, month, 1, 0, 0, 0, 0, 0, -1))
        if when > until:
            return seen


def summarize(surveys, in_plan=()):
    """Each RF channel that locked at least once in ``surveys``: how often, how well, and what
    it was called, best first.

    ``lock_share``: of the sweeps that scanned it, the share it locked in. ``steady_share``: of
    those locks, the share that held through the whole dwell. ``in_plan``: whether the RF
    channel is one this node's last rescan kept; a station heard here that is not is a DX
    catch the plan does not have."""
    stations = {}
    for survey in surveys:
        for channel in survey.get("channels") or ():
            rf = channel.get("rf")
            if not isinstance(rf, int):
                continue
            entry = stations.setdefault(rf, {"rf": rf, "scanned": 0, "locked": 0, "steady": 0,
                                             "tsid": None, "names": [], "first_locked_at": None,
                                             "last_locked_at": None, "_snr": [], "_signal": []})
            entry["scanned"] += 1
            if not channel.get("locked"):
                continue
            at = survey.get("started_at")
            entry["locked"] += 1
            entry["steady"] += channel.get("lock_ratio") == 1.0
            entry["first_locked_at"] = entry["first_locked_at"] or at
            entry["last_locked_at"] = at
            if channel.get("tsid") is not None:
                entry["tsid"] = channel["tsid"]
            if channel.get("names"):
                entry["names"] = channel["names"]
            for key, values in (("snr_db", entry["_snr"]), ("signal_percent", entry["_signal"])):
                if isinstance(channel.get(key), dict):
                    values.append(channel[key])
    plan = {int(rf) for rf in in_plan}
    result = []
    for entry in stations.values():
        if not entry["locked"]:
            continue
        snr, signal = entry.pop("_snr"), entry.pop("_signal")
        steady = entry.pop("steady")
        entry.update({
            "lock_share": round(entry["locked"] / entry["scanned"], 3),
            "steady_share": round(steady / entry["locked"], 3),
            "snr_db": _overall(snr), "signal_percent": _overall(signal),
            "in_plan": entry["rf"] in plan,
        })
        result.append(entry)
    result.sort(key=lambda entry: (-entry["lock_share"], -((entry["snr_db"] or {}).get("mean") or 0), entry["rf"]))
    return result


def _overall(spreads):
    """``{min, max, mean}`` over several sweeps' spreads: the lowest low, the highest high, the
    mean of their means."""
    lows = [item["min"] for item in spreads if item.get("min") is not None]
    highs = [item["max"] for item in spreads if item.get("max") is not None]
    means = [item["mean"] for item in spreads if item.get("mean") is not None]
    if not means:
        return None
    return {"min": min(lows) if lows else None, "max": max(highs) if highs else None,
            "mean": round(sum(means) / len(means), 1)}
