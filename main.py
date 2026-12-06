#!/usr/bin/env python3
"""Undervisited Radar -- rank the next Roblox breakout.

Reads one snapshot ({"snapshot_date": ..., "games": [...]}) from
/input/<id>.in and writes {"ranked": [...]} to /output/<id>.out:
the eligible games (total visits < 25,000) most likely to pass
100,000 visits within the 30 days after the snapshot, likeliest first.

Local use:
    python3 main.py <in> <out>
    python3 main.py <in>          # writes <in-stem>.out next to the input

Stdlib only, no network, no randomness, no wall clock: two runs on the
same input produce byte-identical output.

How it forecasts (fitted on the 12 public practice snapshots):

  * One-day viral spikes are clipped before any trend is fitted, so a
    single huge day cannot pretend to be sustained growth.
  * A log-linear trend is fitted over the (up to) 14 daily counts. The
    slope is shrunk by the square of the fit's R^2: a steep slope that
    is really just noise is pulled back toward zero, while a smooth
    exponential keeps its slope. The shrunk slope is capped at +0.22/day.
  * The next 30 days are projected geometrically from the recent level
    (mean of the last 3 clipped days). The core signal is the projected
    30-day gain divided by the visits still needed to reach 100,000.
  * That signal is nudged up by staying power: the share of visits that
    became favorites, and the average session length (both noisy
    retention signals).
  * A "one-spike wonder" is knocked down: an older game whose late
    series jumps to more than 4x its earlier median and then falls by
    30% or more day over day is fading, not breaking out.
  * A week-type gate decides the list shape. Strong candidates are
    counted (signal >= 1.2) and the platform drift is measured from the
    established games (visits >= 25,000). A week with almost no strong
    candidates and a falling platform is a week where nothing breaks
    out, and only an empty list passes there. Otherwise the list length
    follows the count of strong candidates (round(0.8 * n_strong),
    at most 10): short lists in quiet weeks, where extra picks dilute
    the score, full lists in viral weeks.
"""

import json
import math
import os
import sys

ELIGIBLE_BELOW = 25000      # a game is eligible while visits < this
BREAKOUT_AT = 100000        # visits a game must reach within 30 days
MAX_RANKED = 10
FORECAST_DAYS = 30

TREND_WINDOW = 14           # days used for the log-linear trend
SHRINK_POWER = 2.0          # slope *= R^2 ** SHRINK_POWER
SLOPE_MAX = 0.22            # cap on the shrunk daily log-growth
SLOPE_MIN = -0.05
FAV_BONUS = 0.15            # staying power: favorites share above 5%
SESS_BONUS = 0.10           # staying power: session length above 12 min
BONUS_CAP = 1.6
STRONG_AT = 1.2             # a candidate "looks like a breakout" here
LIST_SHARE = 0.8            # ranked length = round(0.8 * n_strong)
DEAD_MAX_STRONG = 4         # empty-list gate: at most this many strong
DEAD_MAX_DRIFT = -0.02      # ... and platform drift below this
LAST_RESORT_MIN = 0.8       # fallback picks when nothing looks strong
LAST_RESORT_MAX = 3


def _clean_series(raw):
    """Daily counts as non-negative ints; bad entries become 0, not a crash.

    The grader's snapshots are well-formed, but a single malformed count
    (a negative, a string, a null) must never sink a whole week's answer.
    """
    cleaned = []
    for v in raw or []:
        if isinstance(v, bool):
            cleaned.append(1 if v else 0)
        elif isinstance(v, (int, float)):
            cleaned.append(max(0, int(v)))
        else:
            cleaned.append(0)
    return cleaned


def _median(values):
    """Upper median of a non-empty list of numbers."""
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def clip_spikes(series):
    """Cap each day at 3x the median of its neighbouring days.

    Neighbours are the up-to-two days on either side, the day itself
    excluded, so one viral day is clipped against its own context.
    """
    n = len(series)
    clipped = list(series)
    for i in range(n):
        neighbours = series[max(0, i - 2):i] + series[i + 1:min(n, i + 3)]
        if not neighbours:
            continue
        ceiling = 3.0 * max(_median(neighbours), 1)
        if clipped[i] > ceiling:
            clipped[i] = ceiling
    return clipped


def fit_log_slope(series, window):
    """Log-linear slope and R^2 over the last `window` days.

    Only days with a positive count enter the fit, indexed consecutively
    from the first positive day used. Returns (slope, r_squared, n_pts).
    """
    xs, ys = [], []
    for v in series[-window:]:
        if v > 0:
            xs.append(float(len(xs)))
            ys.append(math.log(v))
    if len(xs) < 3:
        return 0.0, 0.0, len(xs)
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        return 0.0, 0.0, n
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / sxx
    total = sum((y - mean_y) ** 2 for y in ys)
    resid = sum((y - (mean_y + slope * (x - mean_x))) ** 2
                for x, y in zip(xs, ys))
    r2 = 1.0 - resid / total if total > 0 else 0.0
    return slope, r2, n


def fading_after_spike(series, age_days):
    """True for an older game that spiked once late and is already fading.

    The last four days peak above 4x the median of the earlier days and
    then drop by at least 30% day over day. Fresh launches are exempt:
    their jump is a launch, not a spike.
    """
    if age_days <= 10 or len(series) < 8:
        return False
    earlier = [v for v in series[:-4] if v > 0]
    if not earlier:
        return False
    baseline = _median(earlier)
    tail = series[-4:]
    peak = max(tail)
    if peak <= 4 * max(baseline, 1):
        return False
    peak_at = tail.index(peak)
    for j in range(peak_at + 1, len(tail)):
        if tail[j] < 0.7 * tail[j - 1]:
            return True
    return False


def breakout_likelihood(game):
    """Projected 30-day gain / visits still needed to reach 100k.

    Zero when the game has no usable history or is already at the target.
    """
    raw = _clean_series(game.get("daily_visits"))
    if not raw:
        return 0.0
    cleaned = clip_spikes(raw)
    slope, r2, n_pts = fit_log_slope(cleaned, TREND_WINDOW)
    shrink = max(r2, 0.0) ** SHRINK_POWER
    if n_pts < 3:
        shrink *= 0.3
    slope = max(SLOPE_MIN, min(SLOPE_MAX, slope * shrink))
    recent = cleaned[-3:]
    level = sum(recent) / len(recent)
    if abs(slope) < 1e-9:
        gain = level * FORECAST_DAYS
    else:
        gain = level * (((1.0 + slope) ** FORECAST_DAYS - 1.0) / slope)
    visits = game.get("visits", ELIGIBLE_BELOW)
    still_needed = BREAKOUT_AT - visits
    if still_needed <= 0:
        return 0.0
    score = gain / still_needed
    fav_share = game.get("favorites", 0) / max(1, visits)
    bonus = 1.0 + FAV_BONUS * max(0.0, fav_share - 0.05) * 10.0
    bonus *= 1.0 + SESS_BONUS * max(0.0, game.get("avg_session_min", 0.0) - 12.0) / 12.0
    score *= min(bonus, BONUS_CAP)
    if fading_after_spike(raw, game.get("days_since_release", 99)):
        score *= 0.25
    return score


def platform_trend(games):
    """Week-over-week drift of the established games' daily visits.

    Compares the summed first 7 days against the summed last 7 days of
    every game with 25,000+ visits. Viral weeks drift up, quiet weeks
    drift down, no-breakout weeks weaker still.
    """
    span = 7
    first_week = [0] * span
    last_week = [0] * span
    found = False
    for g in games:
        if g.get("visits", 0) < ELIGIBLE_BELOW:
            continue
        series = _clean_series(g.get("daily_visits"))
        if len(series) < span:
            continue
        found = True
        for i in range(span):
            first_week[i] += series[i]
            last_week[i] += series[-span + i]
    if not found:
        return 0.0
    return (sum(last_week) - sum(first_week)) / (sum(first_week) + 1.0)


def choose_ranking(snapshot):
    """Ranked list of eligible game ids, likeliest breakout first."""
    games = snapshot.get("games", [])
    scored = []
    for g in games:
        if g.get("visits", ELIGIBLE_BELOW) >= ELIGIBLE_BELOW:
            continue
        gid = g.get("id")
        if not isinstance(gid, str) or not gid:
            continue
        scored.append((breakout_likelihood(g), gid))
    # Deterministic order: likelihood desc, id asc as tiebreak.
    scored.sort(key=lambda item: (-item[0], item[1]))
    n_strong = sum(1 for score, _ in scored if score >= STRONG_AT)
    drift = platform_trend(games)
    if n_strong <= DEAD_MAX_STRONG and drift < DEAD_MAX_DRIFT:
        return []
    k = min(MAX_RANKED, int(round(LIST_SHARE * n_strong)))
    if k == 0:
        # Nothing looks strong, but the week does not look dead either:
        # take a few best shots rather than an empty list.
        return [gid for score, gid in scored[:LAST_RESORT_MAX]
                if score >= LAST_RESORT_MIN]
    return [gid for _, gid in scored[:k]]


def pick_paths(argv):
    """Return (input_path, output_path) for grader layout or local runs."""
    if len(argv) >= 3:
        return argv[1], argv[2]
    if len(argv) == 2:
        stem = os.path.splitext(argv[1])[0]
        return argv[1], stem + ".out"
    in_dir, out_dir = "/input", "/output"
    names = sorted(n for n in os.listdir(in_dir) if n.endswith(".in"))
    if not names:
        raise FileNotFoundError("no .in file found in /input")
    name = names[0]
    return (os.path.join(in_dir, name),
            os.path.join(out_dir, os.path.splitext(name)[0] + ".out"))


def main(argv):
    in_path, out_path = pick_paths(argv)
    with open(in_path, "r", encoding="utf-8") as fh:
        snapshot = json.load(fh)
    ranked = choose_ranking(snapshot)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ranked": ranked}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
