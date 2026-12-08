"""
Health × lifestyle correlation analysis + weekly experiment tracking.

GET  /api/health/correlations   – Pearson r + p-value between lifestyle factors
                                   and health outcomes (weekly-binned, 90 days)
GET  /api/health/experiment     – This week's active experiment (generates if needed)
DELETE /api/health/experiment   – Dismiss experiment, record outcome metrics
GET  /api/health/experiments    – Full history of past experiments with outcomes

Factors
───────
• avg_steps       – daily step count average (Withings)
• avg_hr          – resting heart rate average (Withings, sparse)
• avg_sleep_score – Withings sleep score (0–100)
• avg_sleep_hours – total sleep time in hours
• avg_spo2        – blood oxygen saturation %
• habit_rate      – fraction of habit-days completed (0–1)
• cards_done      – tasks marked complete in the window
"""

import json
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Request
from scipy.stats import pearsonr, ttest_ind
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from deps import get_db, llm_client, LLM_MODEL, local_date, reasoning_kwargs, to_local_date, utc_offset_minutes
from routers.habits import check_habit_row
from settings import Settings
from streak import get_trip_date_set

router = APIRouter()

_SUMMARY_CACHE: dict[str, tuple[float, str]] = {}
_SUMMARY_TTL = 3600  # 1 hour


# ── ISO week helpers ──────────────────────────────────────────────────────────

def _isoweek(d: str) -> str:
    dt = date.fromisoformat(d)
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def _week_start(wk: str) -> date:
    y, w = int(wk[:4]), int(wk[6:])
    jan4 = date(y, 1, 4)
    return jan4 - timedelta(days=jan4.weekday()) + timedelta(weeks=w - 1)


def _current_isoweek(today: date | None = None) -> str:
    """ISO week string for `today`. `today` should almost always be passed explicitly
    (the caller's client-local date, from deps.local_date(request)) -- the server runs
    UTC (Cloud Run), so the no-arg default (date.today(), server-UTC) silently computes
    the wrong week for part of the day for any non-UTC user, right at the Sunday/Monday
    boundary specifically. See check_habit_for_workout's fix for the bug this caused:
    it received a correct local `today` but ignored it for its own week lookup, so a
    workout logged in the hours where UTC has already rolled to Monday but the user's
    local day is still Sunday would silently fail to match that week's still-active
    experiment. The no-arg fallback is kept only for call sites that don't have a
    request/local date available (e.g. the legacy AppSetting migration below) and where
    day-level precision doesn't matter."""
    d = today or date.today()
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def check_habit_for_workout(db: Session, workout_type: str, today: date) -> models.Habit | None:
    """If there's an active workout-routine experiment targeting workout_type, check off
    its linked habit for today. Matches on type only, not on hitting workout_target_value
    -- this is a lightweight "did you do the routine today" signal, not the statistical
    adherence check (that's computed separately from workout_experiment_avg/workout_p at
    outcome time). Returns the habit that got checked, or None if nothing matched.

    Matching is on status alone, not a week/window check -- at most one experiment is ever
    active at a time (enforced by a partial unique index), so there's nothing else an
    active workout-type experiment could be other than "the current one." `today` is still
    needed below for check_habit_row's own "which day" parameter, independent of this."""
    exp = (
        db.query(models.HealthExperiment)
        .filter_by(status="active")
        .filter(models.HealthExperiment.workout_type == workout_type)
        .first()
    )
    if not exp or not exp.habit_id:
        return None
    habit = db.query(models.Habit).filter_by(id=exp.habit_id, archived=False).first()
    if not habit:
        return None
    check_habit_row(db, habit.id, today, from_workout=True)
    return habit


def check_workout_for_habit(db: Session, habit_id: int, today: date) -> models.WorkoutEntry | None:
    """The mirror of check_habit_for_workout (workout -> habit): if habit_id is the linked
    habit of an active workout-routine experiment, auto-log a workout entry for today at
    the experiment's target value. Assumes the target was hit exactly rather than asking
    for the real distance, so checking the habit off stays a single tap -- see the "row 1.2
    miles" bug report this was built for. Called from check_habit_row itself
    (from_workout=False path) rather than from each manual-checkoff call site individually,
    so any future caller of check_habit_row gets this for free without remembering to wire
    it up. No-ops (returns None) if habit_id isn't linked to an active workout-routine
    experiment, or if a workout of that type is already logged today (a real logged workout
    always takes precedence over a synthetic one -- never overwrites or duplicates it).

    Matching is on status + habit_id alone, same reasoning as check_habit_for_workout's own
    docstring -- no week/window check needed, at most one experiment is ever active."""
    exp = (
        db.query(models.HealthExperiment)
        .filter_by(status="active", habit_id=habit_id)
        .filter(models.HealthExperiment.workout_type.isnot(None))
        .first()
    )
    if not exp:
        return None

    day_start = datetime.combine(today, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    already_logged = (
        db.query(models.WorkoutEntry)
        .filter(
            models.WorkoutEntry.type == exp.workout_type,
            models.WorkoutEntry.logged_at >= day_start,
            models.WorkoutEntry.logged_at < day_end,
        )
        .first()
    )
    if already_logged:
        return None

    entry = models.WorkoutEntry(
        type=exp.workout_type,
        value=exp.workout_target_value,
        unit=exp.workout_unit,
        logged_at=day_start.replace(hour=12),
        raw_input=f"Auto-logged from completing \"{exp.action or exp.text}\"",
    )
    db.add(entry)
    db.flush()
    return entry


def check_habit_for_food(db: Session, food_name: str, today: date) -> models.Habit | None:
    """If a non-archived habit is auto-tracking food_name as a food-increase target (see
    the Habit.food_increase_name docstring in models.py), check it off for today once
    enough of it has been logged today. Mirrors check_habit_for_workout: a food-increase
    habit's success, like a workout's, is a positive event (logging a matching
    FoodEntry), so -- unlike the absence-based food-elimination path below -- it can
    react to that event the moment it happens, straight from the food-log write.

    food_increase_target is a DAILY quantity (e.g. "eat 2 protein bars" means 2 PER DAY,
    not 2 for the whole week -- see models.py's docstring and _EXPERIMENT_SYSTEM) -- so
    unlike check_habit_for_workout's type-only match, this counts today's matching
    entries and only checks off once the count reaches the target. A real live bug this
    fixes: the old version checked off on the FIRST matching entry regardless of target,
    which combined with a weekly-total target made "eat protein bar 10 times" read as
    satisfied after just one bar, and more generally made any quantity-style target
    meaningless. Matching is case-insensitive exact-name, same convention as
    check_food_avoidance_habits' own FoodEntry.name comparison. Returns the habit that
    got checked, or None if nothing matched or the daily target isn't met yet."""
    name = food_name.strip().lower()
    habit = (
        db.query(models.Habit)
        .filter_by(food_increase_name=name, archived=False)
        .first()
    )
    if not habit:
        return None

    day_start = datetime.combine(today, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    logged_today = sum(
        1 for e in db.query(models.FoodEntry).filter(
            models.FoodEntry.consumed_at >= day_start,
            models.FoodEntry.consumed_at < day_end,
        ).all()
        if e.name.strip().lower() == name
    )
    target = habit.food_increase_target or 1
    if logged_today < target:
        return None

    check_habit_row(db, habit.id, today, from_workout=True)
    return habit


_FOOD_AVOID_LOOKBACK_DAYS = 3  # re-check this many trailing completed days, not just yesterday


def check_food_avoidance_habits(db: Session, today: date) -> None:
    """Auto-complete food-elimination habits for any trailing day the target food was NOT
    logged. This is the mirror-image problem to check_habit_for_workout: a workout habit's
    success is a positive event (logging the workout), so it can react to that event the
    moment it happens. A food-elimination habit's success is an ABSENCE -- there's no event
    to react to when nothing gets logged, so it can never be triggered from a food-log write
    the way check_habit_for_workout reacts to a WorkoutEntry. Instead this is called from the
    Health page's own GET (with the caller's real local date) and once a day from the
    background scheduler as a backstop for whenever nobody visits that page. Only judges days
    strictly BEFORE `today` -- today's log isn't finished yet, so its absence can't be judged
    yet. Re-checks a trailing few days, not just yesterday, since a food entry can be logged
    or corrected after the fact -- same rationale as _auto_check_habits' Withings lookback
    window. No tz_offset parameter needed: `today` must already be the caller's local date
    (see deps.local_date), and FoodEntry.consumed_at is stored as a naive local wall-clock
    time already, not a UTC instant -- see models.py's timezone docstring."""
    habits = (
        db.query(models.Habit)
        .filter(models.Habit.food_avoid_name.isnot(None), models.Habit.archived == False)  # noqa: E712
        .all()
    )
    if not habits:
        return

    for habit in habits:
        exp = (
            db.query(models.HealthExperiment)
            .filter_by(habit_id=habit.id)
            .order_by(models.HealthExperiment.id.desc())
            .first()
        )
        started_floor = date.fromisoformat(exp.started_on) if exp else None

        for days_back in range(1, _FOOD_AVOID_LOOKBACK_DAYS + 1):
            day = today - timedelta(days=days_back)
            if started_floor and day < started_floor:
                break
            day_str = day.isoformat()
            if db.query(models.HabitCompletion).filter_by(habit_id=habit.id, date=day_str).first():
                continue
            day_start = day_str
            day_end = (day + timedelta(days=1)).isoformat()
            eaten = any(
                e.name.strip().lower() == habit.food_avoid_name
                for e in db.query(models.FoodEntry).filter(
                    models.FoodEntry.consumed_at >= day_start,
                    models.FoodEntry.consumed_at < day_end,
                ).all()
            )
            if not eaten:
                check_habit_row(db, habit.id, day, from_workout=True)


# Workout-type -> category, shared between _load_weekly_obs's cardio_days/strength_days
# correlation factors and _established_workout_categories' "which category is the user
# neglecting" check (both need the same categorization, so it's defined once here rather
# than duplicated).
CARDIO_TYPES = {"run", "cycle", "row", "swim", "sport"}


_TRIP_EXCLUDED_METRICS = {"weight", "fat_ratio"}


def _daily_metric_values(db: Session, start_str: str, trip_days: set[str]) -> dict[str, dict[str, float]]:
    """date -> {metric: value} for every WithingsMeasurement from start_str onward. Trip
    days are excluded for weight/fat_ratio specifically (see _load_weekly_obs's own
    docstring for why only those two) -- shared by _load_weekly_obs's calendar-week
    binning and _rolling_obs's rolling-window binning, so both stay faithful to the exact
    same trip-day rule without duplicating it."""
    measurements = (
        db.query(models.WithingsMeasurement)
        .filter(models.WithingsMeasurement.date >= start_str)
        .order_by(models.WithingsMeasurement.date)
        .all()
    )
    by_date: dict[str, dict[str, float]] = {}
    for m in measurements:
        if m.date in trip_days and m.metric in _TRIP_EXCLUDED_METRICS:
            continue
        by_date.setdefault(m.date, {})[m.metric] = m.value
    return by_date


# ── Shared data loader ────────────────────────────────────────────────────────

def _load_weekly_obs(
    db: Session, today: date, days: int = 90, tz_offset_minutes: int = 0,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Return (weight_obs, fat_obs, hydration_obs) — weekly-binned observations. hydration_obs
    (water weight, kg) only feeds the passive Correlation Scatter Plots feature
    (_compute_correlations/_compute_segments via GET /api/health/correlations) -- unlike
    weight/fat_ratio, it is NOT used by the active weekly Health Experiments system
    (_record_outcome, _generate_experiment), which stays scoped to weight/fat outcomes only.

    Trip days (see streak.get_trip_date_set) are handled differently depending on what the
    signal is actually for, not blanket-excluded everywhere:
    - weight/fat_ratio (the outcome the experiment verdict is built on) skip trip days --
      these are genuinely noisy measurements while traveling (different scale, water
      retention, disrupted schedule), closer to measurement error than a real physiological
      trend worth attributing to whatever routine is being tested.
    - habit completions skip trip days too, for consistency with streak.py's own existing
      rule that a trip day is a neutral non-event for a habit, not a miss -- the correlation/
      experiment layer should agree with the streak layer about what a trip day means.
    - steps, heart rate, sleep, spo2, food quality/calories, and workout days are
      deliberately NOT excluded, even though travel affects all of them too -- these feed
      _CONFOUND_VARS and the correlation factors, whose whole job is to catch "something
      other than the tested routine explains this week's outcome." Excluding trip days from
      these would hide exactly the disruption the confound check exists to surface (e.g. a
      travel week's calorie/step shift should still trip the >15% confound caveat, not get
      quietly averaged away). Card completions were never covered by trip mode and stay as-is.
    A day is simply skipped where it applies, not replaced with anything -- a week that was
    partly traveled still gets a real weight/fat average from its remaining non-trip days; a
    week that was entirely traveled naturally drops out of week_avgs below with no special-
    casing needed."""
    start_str = (today - timedelta(days=days)).isoformat()
    trip_days = get_trip_date_set(db, today)
    by_date = _daily_metric_values(db, start_str, trip_days)

    active_habit_count = (
        db.query(models.Habit)
        .filter(
            models.Habit.archived == False,        # noqa: E712
            models.Habit.health_metric == None,  # noqa: E711
        )
        .count()
    )
    completions_by_date: dict[str, int] = {}
    for hc in db.query(models.HabitCompletion).filter(
        models.HabitCompletion.date >= start_str
    ).all():
        if hc.date in trip_days:
            continue
        completions_by_date[hc.date] = completions_by_date.get(hc.date, 0) + 1

    cards_done_by_date: dict[str, int] = {}
    for card in db.query(models.Card).filter(
        models.Card.completed == True,           # noqa: E712
        models.Card.completed_at.isnot(None),
        models.Card.completed_at >= start_str,
    ).all():
        # completed_at is a UTC instant -- must convert to the client's local date
        # before bucketing, or completions near local midnight land on the wrong day.
        d = to_local_date(card.completed_at, tz_offset_minutes).isoformat()
        cards_done_by_date[d] = cards_done_by_date.get(d, 0) + 1

    # Food quality + calories + sodium: collect per-day scores to weekly-bin later
    food_quality_by_date: dict[str, list[float]] = {}
    food_calories_by_date: dict[str, list[float]] = {}
    food_sodium_by_date: dict[str, list[float]] = {}
    for entry in db.query(models.FoodEntry).filter(
        models.FoodEntry.consumed_at >= start_str
    ).all():
        d_str = str(entry.consumed_at)[:10]
        if entry.quality is not None:
            food_quality_by_date.setdefault(d_str, []).append(float(entry.quality))
        if entry.calories is not None:
            food_calories_by_date.setdefault(d_str, []).append(float(entry.calories))
        if entry.sodium_mg is not None:
            food_sodium_by_date.setdefault(d_str, []).append(float(entry.sodium_mg))

    # Weekly binning
    week_vals: dict[str, dict[str, list[float]]] = {}
    for d, metrics in by_date.items():
        wk = _isoweek(d)
        for metric, val in metrics.items():
            week_vals.setdefault(wk, {}).setdefault(metric, []).append(val)

    week_avgs: dict[str, dict[str, float]] = {
        wk: {m: sum(vs) / len(vs) for m, vs in mdict.items()}
        for wk, mdict in week_vals.items()
    }

    week_completions: dict[str, int] = {}
    for d, cnt in completions_by_date.items():
        wk = _isoweek(d)
        week_completions[wk] = week_completions.get(wk, 0) + cnt

    week_cards: dict[str, int] = {}
    for d, cnt in cards_done_by_date.items():
        wk = _isoweek(d)
        week_cards[wk] = week_cards.get(wk, 0) + cnt

    week_food_quality: dict[str, list[float]] = {}
    for d, scores in food_quality_by_date.items():
        wk = _isoweek(d)
        week_food_quality.setdefault(wk, []).extend(scores)

    week_food_calories: dict[str, list[float]] = {}
    for d, cals in food_calories_by_date.items():
        wk = _isoweek(d)
        week_food_calories.setdefault(wk, []).extend(cals)

    week_food_sodium: dict[str, list[float]] = {}
    for d, sods in food_sodium_by_date.items():
        wk = _isoweek(d)
        week_food_sodium.setdefault(wk, []).extend(sods)

    # Workout days: keyed by date, value is set of workout types logged that day
    workout_days_by_date: dict[str, set[str]] = {}
    for entry in db.query(models.WorkoutEntry).filter(
        models.WorkoutEntry.logged_at >= start_str
    ).all():
        d_str = str(entry.logged_at)[:10]
        workout_days_by_date.setdefault(d_str, set()).add(entry.type)

    week_workout_days: dict[str, int] = {}
    week_cardio_days:  dict[str, int] = {}
    week_strength_days: dict[str, int] = {}
    for d, types in workout_days_by_date.items():
        wk = _isoweek(d)
        week_workout_days[wk]  = week_workout_days.get(wk, 0) + 1
        if types & CARDIO_TYPES:
            week_cardio_days[wk]   = week_cardio_days.get(wk, 0) + 1
        if "strength" in types:
            week_strength_days[wk] = week_strength_days.get(wk, 0) + 1

    def build_obs(outcome_metric: str) -> list[dict]:
        weeks = sorted(wk for wk, avgs in week_avgs.items() if outcome_metric in avgs)
        rows = []
        for i in range(1, len(weeks)):
            curr_wk, prev_wk = weeks[i], weeks[i - 1]
            gap_days = (_week_start(curr_wk) - _week_start(prev_wk)).days
            if gap_days > 21:
                continue
            delta_per_day = (
                week_avgs[curr_wk][outcome_metric] - week_avgs[prev_wk][outcome_metric]
            ) / gap_days
            # Denominator excludes trip days -- completions_by_date already skips them (see
            # this function's docstring), so dividing by a flat 7 would understate a week's
            # real habit rate any time part of it was travel, the same mismatch streak.py's
            # own trip handling was built to avoid.
            ws = _week_start(curr_wk)
            eligible_days = sum(
                1 for d in range(7) if (ws + timedelta(days=d)).isoformat() not in trip_days
            )
            habit_rate = (
                week_completions.get(curr_wk, 0) / (eligible_days * active_habit_count)
                if active_habit_count > 0 and eligible_days > 0 else None
            )
            fq = week_food_quality.get(curr_wk)
            rows.append({
                "date":             curr_wk,
                "delta_per_day":    delta_per_day,
                "avg_steps":        week_avgs[curr_wk].get("steps"),
                "avg_hr":           week_avgs[curr_wk].get("heart_rate"),
                "habit_rate":       habit_rate,
                "cards_done":       week_cards.get(curr_wk) or None,
                "avg_sleep_score":  week_avgs[curr_wk].get("sleep_score"),
                "avg_sleep_hours":  (
                    week_avgs[curr_wk]["sleep_minutes"] / 60
                    if week_avgs[curr_wk].get("sleep_minutes") is not None else None
                ),
                "avg_spo2":         week_avgs[curr_wk].get("spo2"),
                "avg_food_quality":  sum(fq) / len(fq) if fq else None,
                "avg_calories":      sum(fc) / len(fc) if (fc := week_food_calories.get(curr_wk)) else None,
                "avg_sodium":        sum(fs) / len(fs) if (fs := week_food_sodium.get(curr_wk)) else None,
                "workout_days":      week_workout_days.get(curr_wk) or None,
                "cardio_days":       week_cardio_days.get(curr_wk)  or None,
                "strength_days":     week_strength_days.get(curr_wk) or None,
            })
        return rows

    return build_obs("weight"), build_obs("fat_ratio"), build_obs("hydration")


def _window_for(d: str, anchor_start: date, duration_days: int) -> str:
    """Which duration_days-sized tile a date falls into, given tiles aligned so one
    boundary falls exactly on anchor_start -- the rolling-window equivalent of
    _isoweek(d) for real calendar weeks. Tiles extend in both directions from the
    anchor (virtually all real data is before it, since it's an experiment's own
    started_on), using floor division so a date just before anchor_start lands in the
    preceding tile rather than spilling into the anchor's own. Returns that tile's own
    start date as an isoformat string."""
    delta_days = (date.fromisoformat(d) - anchor_start).days
    tile_index = delta_days // duration_days
    return (anchor_start + timedelta(days=tile_index * duration_days)).isoformat()


def _rolling_obs(
    db: Session, today: date, anchor_start: date, duration_days: int, days: int = 90,
) -> tuple[list[dict], list[dict]]:
    """Weight/fat rolling-window observations, analogous to _load_weekly_obs's build_obs
    but tiled in duration_days-sized windows anchored so one tile boundary falls exactly
    on anchor_start (an experiment's own started_on) instead of real ISO calendar weeks.
    Used by _record_outcome so an experiment that didn't start on a Monday still gets a
    real weight/fat delta measured against its own genuine window, rather than being
    forced into a calendar week it never actually ran in.

    Each row's delta_per_day = (this tile's avg - the immediately preceding tile's avg) /
    duration_days -- the exact same adjacent-window momentum definition build_obs uses
    for real weeks, just re-anchored. Tiles with zero data drop out entirely (same
    "an entirely-traveled week contributes nothing" behavior _load_weekly_obs already
    has for calendar weeks), and the gap-continuity guard scales with duration_days
    instead of a hardcoded 21 days. Averaging a tile that's still in progress (the
    experiment's own, if dismissed/skipped early) naturally reflects however many real
    days of data exist in it so far -- no proration special-casing needed here, unlike
    the habit-completion-rate fix in _record_outcome, which does need one (a tile with
    partial data still looks like a normal, if noisier, average; a habit-completion
    fraction divided by the WRONG denominator is a different, more direct kind of wrong).

    Returns (weight_rows, fat_rows); each row is {"window_start": "YYYY-MM-DD",
    "delta_per_day": float, "avg_calories": float|None, "avg_steps": float|None} -- only
    the fields _record_outcome's baseline/confound computation actually needs, not the
    full factor set _load_weekly_obs's rows carry for the passive correlation page."""
    start_str = (today - timedelta(days=days)).isoformat()
    trip_days = get_trip_date_set(db, today)
    by_date = _daily_metric_values(db, start_str, trip_days)

    food_calories_by_date: dict[str, list[float]] = {}
    for entry in db.query(models.FoodEntry).filter(models.FoodEntry.consumed_at >= start_str).all():
        if entry.calories is not None:
            d_str = str(entry.consumed_at)[:10]
            food_calories_by_date.setdefault(d_str, []).append(float(entry.calories))

    tile_vals: dict[str, dict[str, list[float]]] = {}
    for d, metrics in by_date.items():
        tile = _window_for(d, anchor_start, duration_days)
        for metric, val in metrics.items():
            tile_vals.setdefault(tile, {}).setdefault(metric, []).append(val)

    tile_calories: dict[str, list[float]] = {}
    for d, cals in food_calories_by_date.items():
        tile = _window_for(d, anchor_start, duration_days)
        tile_calories.setdefault(tile, []).extend(cals)

    tile_avgs: dict[str, dict[str, float]] = {
        tile: {m: sum(vs) / len(vs) for m, vs in mdict.items()}
        for tile, mdict in tile_vals.items()
    }

    def build(outcome_metric: str) -> list[dict]:
        tiles = sorted(t for t, avgs in tile_avgs.items() if outcome_metric in avgs)
        rows = []
        for i in range(1, len(tiles)):
            curr, prev = tiles[i], tiles[i - 1]
            gap_days = (date.fromisoformat(curr) - date.fromisoformat(prev)).days
            if gap_days > 3 * duration_days:
                continue
            delta_per_day = (tile_avgs[curr][outcome_metric] - tile_avgs[prev][outcome_metric]) / gap_days
            cals = tile_calories.get(curr)
            rows.append({
                "window_start": curr,
                "delta_per_day": delta_per_day,
                "avg_calories": sum(cals) / len(cals) if cals else None,
                "avg_steps": tile_avgs[curr].get("steps"),
            })
        return rows

    return build("weight"), build("fat_ratio")


# ── Existing-routine detection (for incremental experiment proposals) ─────────

def _trip_days_in_window(db: Session, today: date, window_start: str) -> int:
    """How many days of [window_start, today] were inside a Trip -- used to shrink a
    fixed-window rate/frequency denominator so a recent trip doesn't make an otherwise
    well-established routine look less consistent than it really is. Unlike
    _load_weekly_obs's confound signals (steps, food, workouts -- see that function's
    docstring), "was this routine kept up enough to be worth an incremental experiment"
    is a fairness question, not a confound-detection one: the trip itself, not the
    routine, explains a gap during it, so it shouldn't count against the routine."""
    trip_days = get_trip_date_set(db, today)
    today_str = today.isoformat()
    return sum(1 for d in trip_days if window_start <= d <= today_str)


def _established_habits(
    db: Session, today: date,
    min_age_days: int = 14, window_days: int = 21, min_rate: float = 0.6,
    tz_offset_minutes: int = 0,
) -> list[dict]:
    """Non-archived, non-health_metric-linked habits old enough and being
    kept up consistently enough to be candidates for an incremental routine
    experiment ("meditate 15 min instead of 10"). Names are free text, so the
    LLM infers the current numeric target from the name itself (e.g.
    "Meditate 10 min") the same way this file already infers step goals from
    prose elsewhere in _generate_experiment."""
    window_start = (today - timedelta(days=window_days)).isoformat()
    eligible_days = max(window_days - _trip_days_in_window(db, today, window_start), 0)
    habits = (
        db.query(models.Habit)
        .filter(
            models.Habit.archived == False,    # noqa: E712
            models.Habit.health_metric == None,  # noqa: E711
        )
        .all()
    )
    results = []
    for h in habits:
        created = to_local_date(h.created_at, tz_offset_minutes) if h.created_at else today
        if (today - created).days < min_age_days:
            continue
        completed = (
            db.query(models.HabitCompletion)
            .filter(
                models.HabitCompletion.habit_id == h.id,
                models.HabitCompletion.date >= window_start,
            )
            .count()
        )
        rate = completed / eligible_days if eligible_days > 0 else 0
        if rate >= min_rate:
            results.append({"name": h.name, "completion_rate": round(rate, 2)})
    return results


def _established_workouts(
    db: Session, today: date,
    window_days: int = 42, min_sessions: int = 3,
) -> list[dict]:
    """WorkoutEntry types logged consistently enough to be candidates for an
    incremental routine experiment ("row 2mi/day instead of 1mi"). `unit` is
    the most common one logged for that type -- WorkoutEntry.unit is free
    text/uninterpreted (per its own model comment), so this is best-effort,
    not a normalized unit system. sessions_per_week's denominator excludes trip days (see
    _trip_days_in_window) -- a real logged session during a trip still counts toward it (that
    really happened), but the window itself shouldn't include days you couldn't reasonably
    have been keeping up the routine, or a recent trip would make an established routine
    under-report its real frequency."""
    window_start = (today - timedelta(days=window_days)).isoformat()
    eligible_weeks = max(window_days - _trip_days_in_window(db, today, window_start), 0) / 7
    entries = (
        db.query(models.WorkoutEntry)
        .filter(
            models.WorkoutEntry.logged_at >= window_start,
            models.WorkoutEntry.value.isnot(None),
        )
        .all()
    )
    by_type: dict[str, list] = {}
    for e in entries:
        by_type.setdefault(e.type, []).append(e)

    results = []
    for wtype, rows in by_type.items():
        if len(rows) < min_sessions:
            continue
        values = [r.value for r in rows]
        units = [r.unit for r in rows if r.unit]
        unit = Counter(units).most_common(1)[0][0] if units else None
        results.append({
            "type": wtype,
            "sessions_per_week": round(len(rows) / eligible_weeks, 1) if eligible_weeks > 0 else 0,
            "avg_value": round(sum(values) / len(values), 2),
            "unit": unit,
        })
    return results


def _neglected_workout_category(established_workouts: list[dict]) -> str | None:
    """Which broad workout category (cardio vs. strength) is completely absent from the
    user's established routines while the OTHER one is well-represented -- a candidate
    for "introduce something new" rather than only ever proposing an incremental change
    to what's already established (see _EXPERIMENT_SYSTEM's category-gap guidance).
    Returns the MISSING category name, or None when both or neither are represented --
    "neither" isn't a clear enough gap to single out one over the other."""
    types = {w["type"] for w in established_workouts}
    has_cardio = bool(types & CARDIO_TYPES)
    has_strength = "strength" in types
    if has_cardio and not has_strength:
        return "strength"
    if has_strength and not has_cardio:
        return "cardio"
    return None


def _established_foods(
    db: Session, today: date,
    window_days: int = 21, min_days: int = 4,
) -> list[dict]:
    """Food names logged on enough distinct days recently to be candidates for
    an elimination/reduction experiment ("cut out coffee this week"). Matched
    by exact name (case-insensitive) -- FoodEntry.name is free text with no
    canonical grouping, so near-duplicate phrasings of the same food (e.g.
    "coffee" vs "black coffee") won't be merged. Counts distinct DAYS rather
    than raw entry count so multiple same-day mentions don't inflate the
    frequency. Capped to the 8 most frequent, mirroring the correlations
    list's own [:6] capping elsewhere in this file. days_per_week's denominator excludes
    trip days (see _trip_days_in_window), same reasoning as _established_workouts."""
    window_start = (today - timedelta(days=window_days)).isoformat()
    eligible_weeks = max(window_days - _trip_days_in_window(db, today, window_start), 0) / 7
    entries = (
        db.query(models.FoodEntry)
        .filter(models.FoodEntry.consumed_at >= window_start)
        .all()
    )
    days_by_name: dict[str, set[str]] = {}
    for e in entries:
        key = e.name.strip().lower()
        days_by_name.setdefault(key, set()).add(str(e.consumed_at)[:10])

    results = [
        {"name": name, "days_per_week": round(len(days) / eligible_weeks, 1) if eligible_weeks > 0 else 0}
        for name, days in days_by_name.items()
        if len(days) >= min_days
    ]
    results.sort(key=lambda r: -r["days_per_week"])
    return results[:8]


# Correlation factors describing an aggregate over ALL food logged that day (not one
# specific named food) have NO supported way to become a trackable experiment target in
# this app: health_metric only covers Withings-verified steps/fat_ratio/weight, and
# food_avoid_name only covers avoiding one SPECIFIC named food (auto-checked via
# FoodEntry absence) -- there is no Habit field for "stayed under N total calories" or
# "kept diet quality above N," so a proposed experiment here always falls back to a bare,
# unverifiable number with a manual checkbox (see PRODUCT_NOTES.md's 2026-09-29 entry).
#
# A prior version of this gated the two factors on food-logging VOLUME (>=4 distinct
# days/21) rather than excluding them outright, on the theory that the real problem was
# a thin/no baseline. That was wrong: a live DB pull after a repeat user report (2026-10-07)
# showed the LLM proposing raw numeric calorie targets ("Consume ~1,800 kcal daily") week
# after week for a user who logs food almost every day with calorie estimates attached --
# plenty of "baseline," but still nothing the user can self-verify against (they don't
# count calories) and nothing the app can auto-track. The real issue was never data
# volume, it's that this app has no supported mechanism to act on an aggregate calorie/
# diet-quality number at all -- so these two factors are excluded from experiment
# generation unconditionally, not gated on logging history. They remain fully visible on
# the passive Analysis/correlation scatter-plot page (GET /api/health/correlations, via
# _compute_correlations directly) -- that endpoint never calls _generate_experiment, so
# this exclusion has no effect on it; informing the user calories correlate with an
# outcome is fine, prescribing a bare number to act on is the part with no support.
# Defense in depth for the same class of gap as _RAW_CALORIE_TARGET_RE below: even with
# the prompt's explicit "never restate the 7-day duration" instruction in place, the LLM
# sometimes still tacks a redundant day-count back onto "action" (e.g. "do 3 sets of 8
# push-ups each day for 7 days") -- the app already shows the experiment's remaining days
# separately, so this is pure restatement, not new information. Strips only a trailing
# duration clause; "every day"/"daily" elsewhere in the string (the actual frequency,
# not redundant) is left untouched.
_REDUNDANT_ACTION_DURATION_RE = re.compile(
    r'[,.]?\s*(for (the next )?(\d+\s+days?|a week|one week|the week)|this week)\.?\s*$',
    re.I,
)

# A trailing bare "this week" is NOT redundant when it follows a discrete occurrence
# count (the habit/food_increase case in _EXPERIMENT_SYSTEM above, e.g. "Eat protein bar
# 10 times this week" or "Read 2 books this week") -- there it's the one piece of text
# that tells the reader the count is a weekly total rather than a single day's target
# (e.g. the dangerously different "Eat protein bar 10 times" alone). Detected generically
# as a number immediately followed by one trailing word (the count's unit -- "times",
# "books", etc.), since the unit varies and isn't worth enumerating. Only the bare "this
# week" alternative is guarded here; "for N days"/"for the week" immediately after a
# count is still stripped as pure restatement, same as the continuous-action case.
_DISCRETE_COUNT_BEFORE_RE = re.compile(r'\d+\s+\w+\s*$')


def _strip_redundant_action_duration(action: str | None) -> str | None:
    if not action:
        return action
    match = _REDUNDANT_ACTION_DURATION_RE.search(action)
    if not match:
        return action
    before = action[:match.start()]
    clause = match.group(1).strip().lower()
    if clause == "this week" and _DISCRETE_COUNT_BEFORE_RE.search(before):
        return action
    cleaned = (before + action[match.end():]).strip()
    return cleaned or action


_UNSUPPORTED_EXPERIMENT_FACTOR_KEYS = {"avg_calories", "avg_food_quality"}

# Defense in depth for the same gap: even with the factors above removed from its own
# correlation data, an LLM can still propose a generic calorie-counting action out of
# general "common sense" (seen in practice) rather than only ever reacting to what it was
# shown. Matches this codebase's established pattern of backstopping LLM unreliability
# with a deterministic regex rather than trusting prompt instructions alone (see
# CLAUDE.md's Capture/model_plugins section) -- generation_system's own explicit
# prohibition below is the first layer, this is the second.
_RAW_CALORIE_TARGET_RE = re.compile(r'\b\d{3,5}\b(?:\s+\w+){0,2}\s+(?:kcal|calories?)\b', re.I)


def _mentions_unsupported_calorie_target(action, hypothesis, health_metric, routine_type) -> bool:
    """True if the LLM proposed a bare numeric calorie target with none of the
    already-supported structured mechanisms backing it (health_metric for Withings
    metrics, routine_type for workout/habit/food). Checked against action+hypothesis,
    not text, since text is free-form description and action/hypothesis are what's
    actually meant to be acted on and tracked."""
    if health_metric or routine_type:
        return False
    combined = f"{action or ''} {hypothesis or ''}"
    return bool(_RAW_CALORIE_TARGET_RE.search(combined))


# Generic routine_type="habit" experiments (see its branch in _generate_experiment) have
# NO structured field to compare for repeats -- no health_metric, no workout_type, no
# food_name/food_increase_name, just free text (the prompt's own explicit design: "just
# state the new target clearly in the action field; there's no structured field for
# it"). That means, unlike every other experiment type, a repeat here has never had ANY
# deterministic backstop -- it relied entirely on the LLM following the "avoid
# repeating" prompt instruction, which it doesn't reliably do (a real live bug: "do 2
# more tasks than usual" repeating week after week with just the number changed). This
# is a loose keyword-overlap heuristic rather than an exact match, since the LLM varies
# phrasing even when repeating the same underlying idea.
_HABIT_ACTION_STOPWORDS = {
    "a", "an", "the", "to", "of", "your", "you", "this", "that", "week", "day", "days",
    "daily", "every", "times", "time", "do", "for", "and", "or", "at", "least", "more",
    "per", "on", "in", "with", "by", "than", "usual", "instead",
}


def _habit_action_keywords(action: str) -> set[str]:
    words = re.findall(r"[a-z]+", action.lower())
    return {w for w in words if w not in _HABIT_ACTION_STOPWORDS and len(w) > 2}


def _recent_generic_habit_actions(recent: list[models.HealthExperiment]) -> list[str]:
    """Actions from recent experiments that took the generic routine_type="habit" path
    -- identified the same way _generate_experiment's own "habit" branch does: none of
    the structured fields are set, just free text."""
    return [
        r.action for r in recent
        if r.action and not r.health_metric and not r.workout_type
        and not r.food_name and not r.food_increase_name
    ]


def _is_near_duplicate_habit_action(action: str | None, recent: list[models.HealthExperiment]) -> bool:
    """True if a newly proposed generic-habit action shares most of its meaningful
    keywords with a recently tried generic-habit action."""
    if not action:
        return False
    candidate_keywords = _habit_action_keywords(action)
    if not candidate_keywords:
        return False
    for prior_action in _recent_generic_habit_actions(recent):
        prior_keywords = _habit_action_keywords(prior_action)
        if not prior_keywords:
            continue
        overlap = candidate_keywords & prior_keywords
        if len(overlap) / min(len(candidate_keywords), len(prior_keywords)) >= 0.6:
            return True
    return False


def _recent_avg_steps(db: Session, today: date, days: int = 28) -> float | None:
    """Average daily step count over the trailing `days` window, queried straight from
    WithingsMeasurement -- independent of _load_weekly_obs's weekly weight/fat-metric
    binning, which only keeps a week's steps data if that week also had a weight (or fat)
    measurement. _generate_experiment's step-goal fallback below needs the user's real
    recent average regardless of whether weight was also logged, e.g. to compute what "10%
    more than your average" actually means in steps."""
    start = (today - timedelta(days=days)).isoformat()
    values = [
        m.value for m in db.query(models.WithingsMeasurement).filter(
            models.WithingsMeasurement.metric == "steps",
            models.WithingsMeasurement.date >= start,
        ).all()
    ]
    return round(sum(values) / len(values), 1) if values else None


def _safe_fallback_experiment(
    db: Session, today: date, enabled_categories: set[str],
) -> tuple[str, str | None, str | None, str | None, float | None]:
    """(text, hypothesis, action, health_metric, health_goal) for whenever
    _generate_experiment can't trust what it got back -- a genuine LLM call failure, or
    one of its own deterministic backstops raising to reject an unsupported/repeated
    suggestion (see _mentions_unsupported_calorie_target and
    _is_near_duplicate_habit_action). This used to be a bare static string with
    action=None -- which meant NO habit ever got created for it, since habit creation in
    _generate_experiment is gated on `if action:`. A real live bug: the canned text
    literally said "increasing your daily step count by 10% compared to your recent
    average," which reads as a real, computed target, but no number was ever actually
    computed and nothing was ever created to check off -- and this path fires often
    enough (every LLM failure, every rejected suggestion, including every time the
    habit-repeat backstop above now catches a near-duplicate) that users hit it
    regularly, not as a rare edge case.

    Prefers a real steps goal computed from the user's own recent average -- the exact
    same math _mine_step_goal_from_text's _resolve_step_goal uses for a relative "+10%"
    target elsewhere in this file -- when there's enough Withings data to compute one.
    Falls back further to a plain daily habit that needs no stored biometric data at all
    when there isn't, so this path always produces something genuinely trackable rather
    than a placeholder that merely looks like it does.

    Only when "activity" is disabled does this stay a fully inert placeholder (no
    action, so no habit either) -- same posture as the calorie/food-increase category
    backstops elsewhere in this file: a disabled category must never leak through,
    including via this fallback, and there's no other universally safe, data-
    independent suggestion to offer instead without inventing a new category this
    function has no business deciding on its own."""
    if "activity" not in enabled_categories:
        text = (
            "Keep logging your health data -- we'll suggest a new experiment once "
            "there's more to work with."
        )
        return text, None, None, None, None

    recent_avg = _recent_avg_steps(db, today)
    if recent_avg:
        goal = round(recent_avg * 1.10)
        action = f"Walk {goal:,} steps every day"
        text = (
            f"Try increasing your daily step count by 10%, to {goal:,} steps, "
            f"compared to your recent average of {round(recent_avg):,}."
        )
        hypothesis = "More consistent movement should correlate with better weight outcomes."
        return text, hypothesis, action, "steps", float(goal)

    action = "Take a 20-minute walk every day"
    text = "Try a short daily walk -- a simple, low-risk way to move more consistently."
    hypothesis = "More consistent movement should correlate with better weight outcomes."
    return text, hypothesis, action, None, None


def _recent_experiments(db: Session, limit: int = 4) -> list[models.HealthExperiment]:
    """Most recent experiments (any status), for duplicate-avoidance context."""
    return (
        db.query(models.HealthExperiment)
        .order_by(models.HealthExperiment.created_at.desc())
        .limit(limit)
        .all()
    )


def _format_recent_experiment(exp: models.HealthExperiment) -> str:
    if exp.workout_type and exp.workout_target_value is not None:
        unit = f" {exp.workout_unit}" if exp.workout_unit else ""
        return f"{exp.workout_type}: {exp.workout_target_value}{unit}"
    if exp.food_name and exp.food_target_frequency is not None:
        return f"food: {exp.food_name} → {exp.food_target_frequency}x/week"
    if exp.health_metric and exp.health_goal is not None:
        return f"{exp.health_metric}: {exp.health_goal}"
    return exp.action or exp.text or "(no specific target)"


def _nudge_if_near_duplicate(
    health_metric: str | None, health_goal: float | None,
    workout_type: str | None, workout_target_value: float | None,
    prev: models.HealthExperiment | None,
) -> tuple[float | None, float | None]:
    """Deterministic backstop: if the newly generated experiment matches the
    single most recent one on metric/routine with a near-identical target
    (within 5%), bump the target rather than silently repeating it. This is
    insurance regardless of whether the LLM actually followed the "avoid
    repeating" prompt instruction -- the exact bug this feature is fixing."""
    if prev is None:
        return health_goal, workout_target_value
    if (health_metric and prev.health_metric == health_metric
            and health_goal is not None and prev.health_goal is not None):
        if abs(health_goal - prev.health_goal) / max(abs(prev.health_goal), 1e-9) < 0.05:
            health_goal = round(prev.health_goal * 1.2)
    if (workout_type and prev.workout_type == workout_type
            and workout_target_value is not None and prev.workout_target_value is not None):
        if abs(workout_target_value - prev.workout_target_value) / max(abs(prev.workout_target_value), 1e-9) < 0.05:
            workout_target_value = round(prev.workout_target_value * 1.2, 2)
    return health_goal, workout_target_value


# ── Health experiment category preferences ───────────────────────────────────
#
# User-facing categories a weekly experiment can draw from (Settings > Health >
# routers/preferences.py's GET/PUT /api/settings/health-experiment-categories). Based
# on OUTPUT mechanism, not correlation factor, since that's the only thing reliably
# enforceable in code without trusting free-text LLM judgment:
#   - "activity": health_metric (steps/fat_ratio/weight) or routine_type="workout"
#   - "diet":     routine_type="food" (food-elimination -- the only actionable diet
#                 mechanism left; see _UNSUPPORTED_EXPERIMENT_FACTOR_KEYS above for why
#                 calorie/diet-quality targets aren't one)
#   - "habits":   routine_type="habit", the generic catch-all for anything with no
#                 structured mechanism (screen time, meditation, sleep timing, etc.)
#
# "habits" is enforced more loosely than the other two (prompt-data removal only, no
# post-generation hard block) because routine_type="habit" is ALSO the mechanism idea
# 2's missing-workout-category suggestion uses (introducing a brand-new activity has no
# established baseline to validate a structured workout_type/unit against) -- there's no
# way to tell from the persisted record alone whether a "habit" response is a genuine
# Habits-category suggestion or secretly fulfilling an enabled Activity-category gap-fill,
# so hard-blocking all routine_type="habit" responses whenever "habits" is disabled would
# also wrongly kill that legitimate Activity-category path.
EXPERIMENT_CATEGORIES = ["activity", "diet", "habits"]

# _routine_identity's internal category labels ("metric"/"workout"/"food") mapped to the
# user-facing ones above, for filtering last_week_win/top_past_winner by category.
_ROUTINE_CATEGORY_TO_EXPERIMENT_CATEGORY = {
    "metric": "activity", "workout": "activity", "food": "diet",
}

# Correlation factors that are unambiguously about movement/activity -- stripped from
# the prompt's correlation lines when "activity" is disabled, same soft-exclusion
# treatment established_workouts/established_habits/established_foods already get.
_ACTIVITY_FACTOR_KEYS = {"avg_steps", "workout_days", "cardio_days", "strength_days"}


def _enabled_experiment_categories(db: Session) -> set[str]:
    """Categories the user hasn't explicitly disabled. The stored setting is a
    DISABLED list, not an enabled one, so a category added to EXPERIMENT_CATEGORIES
    after this was last saved -- including one that didn't exist yet -- is enabled by
    default (opt-out), never silently excluded just because it's new."""
    disabled = set(json.loads(Settings(db).disabled_experiment_categories or "[]"))
    return set(EXPERIMENT_CATEGORIES) - disabled


# ── Correlation + segment computation ────────────────────────────────────────

FACTORS = [
    ("avg_steps",        "Daily steps"),
    ("avg_hr",           "Resting heart rate"),
    ("avg_sleep_score",  "Sleep score"),
    ("avg_sleep_hours",  "Sleep duration"),
    ("avg_spo2",         "Blood oxygen (SpO2)"),
    ("avg_food_quality", "Diet quality"),
    ("avg_calories",     "Daily calories"),
    ("avg_sodium",       "Daily sodium"),
    ("habit_rate",       "Habit completion rate"),
    ("cards_done",       "Tasks completed"),
    ("workout_days",     "Workout days"),
    ("cardio_days",      "Cardio days"),
    ("strength_days",    "Strength days"),
]


def _compute_correlations(
    weight_obs: list[dict], fat_obs: list[dict], hydration_obs: list[dict] | None = None,
) -> list[dict]:
    """hydration_obs defaults to None/empty so the active Health Experiments generation call
    site (which reuses this function but must not consider water-weight outcomes) is
    unaffected -- only GET /api/health/correlations passes it."""
    correlations = []
    for obs, outcome_label, outcome_unit in [
        (weight_obs, "Weight change",   "kg/day"),
        (fat_obs,    "Body fat change", "%/day"),
        (hydration_obs or [], "Water weight change", "kg/day"),
    ]:
        for fkey, flabel in FACTORS:
            pairs = [
                (row[fkey], row["delta_per_day"])
                for row in obs
                if row.get(fkey) is not None
            ]
            if len(pairs) < 3:
                continue
            xs, ys = zip(*pairs)
            try:
                result = pearsonr(list(xs), list(ys))
                r = round(float(result.statistic), 3)
                p = round(float(result.pvalue), 4)
            except Exception:
                continue
            scatter = [
                {
                    "date": row["date"],
                    "x": round(row[fkey], 3),
                    "y": round(row["delta_per_day"], 5),
                }
                for row in obs
                if row.get(fkey) is not None
            ]
            correlations.append({
                "factor":       flabel,
                "factor_key":   fkey,
                "outcome":      outcome_label,
                "outcome_unit": outcome_unit,
                "r":            r,
                "p":            p,
                "n":            len(pairs),
                "scatter":      scatter,
            })
    correlations.sort(key=lambda c: abs(c["r"]), reverse=True)
    return correlations


def _compute_segments(
    weight_obs: list[dict], fat_obs: list[dict], hydration_obs: list[dict] | None = None,
) -> list[dict]:
    def _segment(obs, fkey, flabel, outcome_label, outcome_unit):
        pairs = sorted(
            [(row[fkey], row["delta_per_day"], row["date"]) for row in obs if row.get(fkey) is not None],
            key=lambda p: p[0],
        )
        if len(pairs) < 4:
            return None
        mid = len(pairs) // 2
        lo, hi = pairs[:mid], pairs[mid:]
        threshold = (pairs[mid - 1][0] + pairs[mid][0]) / 2
        hi_deltas = [y for _, y, _ in hi]
        lo_deltas = [y for _, y, _ in lo]
        p_value = None
        try:
            if len(hi_deltas) >= 2 and len(lo_deltas) >= 2:
                result = ttest_ind(hi_deltas, lo_deltas, equal_var=False)
                p_value = round(float(result.pvalue), 4)
        except Exception:
            pass
        return {
            "factor":       flabel,
            "factor_key":   fkey,
            "outcome":      outcome_label,
            "outcome_unit": outcome_unit,
            "threshold":    round(threshold, 2),
            "p":            p_value,
            "high": {
                "n":           len(hi),
                "mean_factor": round(sum(x for x, _, _ in hi) / len(hi), 1),
                "mean_delta":  round(sum(y for _, y, _ in hi) / len(hi), 5),
            },
            "low": {
                "n":           len(lo),
                "mean_factor": round(sum(x for x, _, _ in lo) / len(lo), 1),
                "mean_delta":  round(sum(y for _, y, _ in lo) / len(lo), 5),
            },
        }

    segments = []
    for obs, outcome_label, outcome_unit in [
        (weight_obs, "Weight change",   "kg/day"),
        (fat_obs,    "Body fat change", "%/day"),
        (hydration_obs or [], "Water weight change", "kg/day"),
    ]:
        for fkey, flabel in FACTORS:
            s = _segment(obs, fkey, flabel, outcome_label, outcome_unit)
            if s:
                s["_abs_diff"] = abs(s["high"]["mean_delta"] - s["low"]["mean_delta"])
                segments.append(s)

    segments.sort(key=lambda s: s["_abs_diff"], reverse=True)
    for s in segments:
        del s["_abs_diff"]
    return segments


# ── LLM summary ───────────────────────────────────────────────────────────────

_SUMMARY_SYSTEM = (
    "You are interpreting personal health correlation data. "
    "Write 2-3 concise sentences summarising the strongest patterns. "
    "Be specific about direction and magnitude. "
    "Note where p-values suggest statistical significance (p < 0.05). "
    "Remind the user that correlation does not imply causation and that "
    "sample sizes are small. Be direct — avoid filler phrases."
)


def _llm_summary(correlations: list[dict]) -> str:
    if not correlations:
        return ""
    key = json.dumps([(c["r"], c["p"], c["factor"], c["outcome"]) for c in correlations[:6]])
    cached = _SUMMARY_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < _SUMMARY_TTL:
        return cached[1]
    lines = [
        f"{c['factor']} vs {c['outcome']}: r={c['r']:+.2f}, p={c['p']:.3f} (n={c['n']})"
        for c in correlations[:6]
    ]
    try:
        client = llm_client()
        resp = client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": _SUMMARY_SYSTEM},
                {"role": "user",   "content": "\n".join(lines)},
            ],
            max_tokens=300,
            **reasoning_kwargs(),
        )
        text = resp.choices[0].message.content.strip()
    except Exception as e:
        # Falls back to "" (an honestly empty summary, not fabricated text) -- the frontend
        # already only renders this section when non-empty. Logged so a real, recurring
        # failure is visible instead of just invisibly losing the summary forever.
        print(f"[correlations] summary generation error: {e}")
        text = ""
    _SUMMARY_CACHE[key] = (time.monotonic(), text)
    return text


# ── LLM experiment generator ──────────────────────────────────────────────────

_EXPERIMENT_SYSTEM = """\
You are a personal health coach. Based on correlation data between lifestyle \
factors and health outcomes (including p-values), suggest one specific \
experiment to try for the next 7 days. Prioritise factors with lower p-values \
(stronger evidence). The experiment should be actionable, measurable, and \
directly connected to the data.

The user message may also include a "Last week's experiment succeeded" section, a \
"Worth revisiting" section, a "Recently tried experiments" section, an "Established \
routines" section, and a missing-category note — see the rules below for how to use \
each. When more than one applies, follow this priority order: (1) "Last week's \
experiment succeeded" — strongly prefer scaling that same routine up; (2) "Worth \
revisiting" — prefer proposing that past winner again; (3) the missing-category note — \
consider introducing a brand-new routine to fill the gap; (4) otherwise, fall back to \
the correlation data / established routines / frequently eaten foods as normal. Only \
drop down a priority level when the one above it isn't present in the user message, or \
genuinely doesn't fit (e.g. the user has clearly moved on from that routine).

Respond with ONLY valid JSON (no markdown, no explanation):
{
  "text": "2-3 sentence description of the experiment and why it's worth trying",
  "hypothesis": "If I [specific action with concrete number], I expect to see Y by end of week",
  "action": "The specific daily action with a CONCRETE NUMBER, e.g. '8,000 steps every day'",
  "health_metric": "steps" | "fat_ratio" | "weight" | null,
  "health_goal": numeric goal value or null,
  "routine_type": "workout" | "habit" | "food" | "food_increase" | null,
  "workout_type": one of the established workout types given, or null,
  "workout_target_value": numeric target or null,
  "workout_unit": the established unit for that workout type, or null,
  "food_name": one of the frequently eaten foods given, or null,
  "food_target_frequency": numeric target occurrences/week, 0 = eliminate entirely, or null,
  "food_increase_name": the specific food/drink/snack the action is about, or null,
  "food_increase_target": numeric DAILY quantity target (how many per day), or null
}

CRITICAL: "action" must ALWAYS contain a specific measurable target — never vague \
phrases like "increase my steps" or "walk more". Always include a concrete number: \
"8,000 steps every day", "45 minutes of walking daily", "7 hours of sleep". \
If the experiment is passive observation with no daily action, set action to null. \
Never restate the experiment's overall 7-day duration inside "action" (e.g. "for 7 \
days", "each day for 7 days", "this week") -- the app already shows how many days \
are left separately, so stating it again here is redundant. Describe only the \
per-day action and its daily frequency ("every day" / "daily" is fine), never the \
total day count.

health_metric/health_goal: ONLY set these when the experiment's primary \
measurable outcome is literally one of the three Withings-tracked metrics: step \
count, body fat percentage, or body weight. The health_goal MUST match the \
number in the action field exactly. Examples: \
"Walk 8,000 steps every day" → health_metric="steps", health_goal=8000. \
"Reduce body fat to 18%" → health_metric="fat_ratio", health_goal=18. \
Examples where you must leave it null: "1 hour of screen-free time", "read \
before bed", "meditate 10 minutes", "no alcohol", "sleep by 10pm" — these are \
behavioral habits that cannot be verified by a Withings device, so \
health_metric MUST be null. When in doubt, set null.

routine_type/workout_*/food_*: an ALTERNATIVE to health_metric/health_goal, never \
more than one of the three groups at once. If "Established routines" lists a \
workout type the user already does regularly (e.g. "row: 3x/week, avg 1.6 mi"), \
you may propose a specific incremental increase to it instead of a fresh \
Withings-metric goal — this is usually MORE interesting than a generic goal \
when a real established routine is available. Set routine_type="workout", \
workout_type to the EXACT type string given, workout_target_value to a \
meaningfully higher number than the established avg (not a trivial +1%), and \
workout_unit to the unit given for that type. The action field must still state \
the concrete target using the SAME numbers you just set, e.g. for \
workout_type="row"/workout_target_value=2/workout_unit="mi" against an \
established avg of 1.6: "Row 2 mi every day instead of your usual ~1.6" — the \
pattern is "<Activity> <workout_target_value> <workout_unit> every day instead \
of your usual ~<established avg>", not a fixed phrase to copy verbatim. If \
instead you want to propose increasing an established HABIT's target (e.g. \
"meditate 15 min instead of 10"), set routine_type="habit" and leave the \
workout_*/food_* fields null — habits are tracked by completion only, so just \
state the new target clearly in the action field; there's no structured field \
for it. A habit target is either a continuous daily amount (minutes, reps done \
every day, e.g. "meditate 15 min every day") or a discrete count of occurrences \
spread across the week (something done on some days but not all, e.g. "read 2 \
books"). For a continuous daily amount, phrase it per the daily-frequency rule \
above -- no day-count needed. For a discrete weekly occurrence count, you MUST \
append "this week" to the number (e.g. "Read 2 books this week", never a bare \
"2 books") -- this is the one exception to "never restate the experiment's \
overall 7-day duration" above, because without it the count reads as a daily \
quota instead of a weekly total. If the target is specifically about \
eating/drinking something, though, use routine_type="food_increase" below \
instead of "habit" -- it gets real auto-tracking from the food log, which the \
generic habit fields can't, and (unlike the discrete weekly count just \
described) it is always a per-day amount, never a weekly total -- see below. \
If "Frequently eaten foods" lists something the \
user eats regularly (e.g. "coffee — ~4.5x/week"), you may instead propose \
reducing or eliminating it for the week to see whether it's linked to the \
outcome. Set routine_type="food", food_name to the EXACT food name given, and \
food_target_frequency to a number LOWER than its current frequency (0 for full \
elimination, or a reduced count for a cutback). The action field must still \
state the concrete target using the SAME food name and number, following the \
pattern "Cut out <food_name> entirely this week" (food_target_frequency=0) or \
"Limit <food_name> to <food_target_frequency>x this week instead of your usual \
~<current frequency>". Conversely, if you want to propose eating/drinking MORE \
of something -- a new food worth trying, or more of an occasional one, whether \
or not it's in "Frequently eaten foods" -- set routine_type="food_increase", \
food_increase_name to the specific food/drink name (your own wording, not \
required to match an established list), and food_increase_target to how many \
to eat EVERY DAY -- a daily quantity (habits in this app are always daily; \
this is NOT a weekly total the way food_target_frequency above is). The \
action field must still state the concrete target using the SAME name and \
number, following the pattern "Eat <food_increase_target> <food_increase_name> \
every day" -- phrase it exactly like a continuous daily habit amount (the \
"meditate 15 min every day" pattern above), never "this week" or any other \
day-count: the linked habit auto-checks off each day you log that food at \
least that many times, the same way a workout-routine habit auto-checks off \
from a matching WorkoutEntry.

CONSISTENCY (important): whichever single group you populate above -- \
health_metric/health_goal, OR routine_type="workout" with workout_*, OR \
routine_type="food" with food_*, OR routine_type="food_increase" with \
food_increase_* -- the other groups' fields must be left null, AND \
"action"/"text"/"hypothesis" must describe that exact same thing. Never write \
an action about a workout routine while health_metric is set to something else \
(or vice versa) -- that combination is invalid even if each field individually \
looks plausible.

Recently tried experiments: avoid proposing the same metric/routine/food with \
the same or a near-identical target as one just tried — either pick a different \
factor/routine/food, or a meaningfully different target (a genuinely bigger \
step, not a token +1%). Repeating the exact same experiment back-to-back \
provides no new information. EXCEPTION: this does NOT apply when "Last week's \
experiment succeeded" or "Worth revisiting" names that same routine below — \
those are deliberate, intentional repeats, not accidental ones, and should get \
a bigger/renewed target rather than being avoided.

Missing-category note: if the user message says a workout category (cardio or \
strength) has no established activity while the other does, you may propose \
trying a single NEW session in that category this week as a first attempt — \
e.g. "Do one 20-minute strength session this week" or "Go for one 20-minute \
run or bike ride this week." There's no established baseline for a brand-new \
category, so set routine_type="habit" (not "workout") and leave workout_*/food_* \
null, same as any other habit-type experiment — the action field just states \
the new activity and a modest, approachable target (frequency or duration), not \
an incremental increase over a prior average that doesn't exist yet.

NEVER propose a bare calorie-intake or "diet quality" target (e.g. "consume \
1,800 kcal daily", "cut 300 calories a day", "improve diet quality") as the \
action, even if it seems like the obvious lever for a weight-related outcome. \
This app has no way to verify or track a daily calorie/diet-quality total \
against a target — unlike steps/fat_ratio/weight (Withings-verified) or a \
specific named food (tracked by the food diary) — so an experiment built \
around one is just an unverifiable number nobody can check off. If calories \
or diet quality seem like the most interesting angle, translate that into one \
of the mechanisms above instead: a specific frequently-eaten food's reduction \
("Frequently eaten foods"), an established workout/habit routine, or a \
Withings metric — or pick the next-strongest correlation factor entirely.\
"""


def _mine_step_goal_from_text(
    db: Session, today: date, routine_type: str | None,
    action: str | None, hypothesis: str | None,
    health_metric: str | None, health_goal: float | None,
) -> tuple[str | None, float | None]:
    """Use prose text as authoritative source for step goals -- the LLM's JSON
    numbers are less reliable than the numbers it writes in action/hypothesis.
    Skipped entirely for routine-based experiments: this fallback exists only to
    recover a Withings step goal, and firing it here risks misreading an
    unrelated number in a workout/habit/food action string."""
    if routine_type in ("workout", "habit", "food"):
        return health_metric, health_goal

    def _extract_steps(text: str | None) -> float | None:
        """Extract a plausible daily step count from text (100-50,000). Accepts
        singular "step" too (e.g. "9,000 step target"), not just "steps" -- still
        requires the number immediately before it, same tight adjacency as before,
        just not hardcoded to the plural."""
        if not text:
            return None
        m = re.search(r'([\d,]+)\+?\s*(?:daily\s+)?steps?\b', text, re.I)
        if m:
            val = float(m.group(1).replace(",", ""))
            return val if 100 <= val <= 50_000 else None
        return None

    def _extract_relative_step_increase(text: str | None) -> float | None:
        """Extract a percentage-based relative step target, e.g. "increase your
        daily step count by 10%" or "10% more steps than your recent average" --
        returns the percentage as a fraction (10% -> 0.10). Despite the system
        prompt's explicit "CRITICAL: always include a concrete number" instruction,
        the LLM sometimes proposes a step goal this way instead -- rather than
        discard the whole experiment, _resolve_step_goal below computes the actual
        number from the user's own recent average, same as it should have."""
        if not text:
            return None
        m = re.search(r'(\d+(?:\.\d+)?)\s*%', text)
        if not m:
            return None
        pct = float(m.group(1))
        return pct / 100 if 0 < pct <= 100 else None

    def _resolve_step_goal(action_text: str | None, hypothesis_text: str | None) -> float | None:
        goal = _extract_steps(action_text) or _extract_steps(hypothesis_text)
        if goal is not None:
            return goal
        pct = (_extract_relative_step_increase(action_text)
               or _extract_relative_step_increase(hypothesis_text))
        if not pct:
            return None
        recent_avg = _recent_avg_steps(db, today)
        return round(recent_avg * (1 + pct)) if recent_avg else None

    def _mentions_steps(text: str | None) -> bool:
        # Word-boundary match on "step"/"steps" -- a plain "steps" substring check
        # missed phrasing like "increase your daily step count", which uses the
        # singular.
        return bool(text) and bool(re.search(r'\bsteps?\b', text, re.I))

    if action and _mentions_steps(action):
        # Action is explicitly about steps — metric must be "steps" regardless of
        # what the LLM put in the JSON (catches fat_ratio/weight confusion).
        health_metric = "steps"
        health_goal = _resolve_step_goal(action, hypothesis)
    elif health_metric == "steps":
        # LLM said steps but no "steps" in action — correct goal from hypothesis
        if health_goal is None or health_goal > 50_000:
            health_goal = _resolve_step_goal(None, hypothesis)
    elif health_metric is None and action:
        # Fallback: action didn't mention "steps" explicitly but hypothesis might
        _hypo_steps = _resolve_step_goal(None, hypothesis)
        if _hypo_steps:
            health_metric = "steps"
            health_goal = _hypo_steps

    # Final guard: clear any remaining implausible step goal
    if health_metric == "steps" and not health_goal:
        health_metric = None
        health_goal = None

    return health_metric, health_goal


def _mine_absolute_metric_goal_from_text(
    action: str | None, hypothesis: str | None,
    health_metric: str | None, health_goal: float | None,
) -> float | None:
    """fat_ratio/weight mirror of _mine_step_goal_from_text's text-mining -- the LLM's
    JSON health_goal is just as unreliable for these two metrics as it is for steps (same
    "prose is authoritative, JSON numbers aren't" reasoning), but until now there was no
    text-mining fallback OR null-guard for them at all: a fat_ratio/weight experiment
    with a missing health_goal silently created a habit with no actual number to check
    against, the exact same "looks trackable but isn't" bug just fixed for steps via
    _safe_fallback_experiment, just reachable from the LLM's own direct response instead
    of only the failure/backstop fallback path.

    Unlike steps, these targets are always absolute (e.g. "reduce body fat to 18%", "get
    down to 165 lbs") -- there's no recent-average relative case to compute from, so if
    there's no number in the JSON and none recoverable from the text either, there is
    nothing to recover; the caller must null health_metric out entirely rather than
    persist an unverifiable goal-less target (same posture as the steps final guard
    above)."""
    if health_goal is not None:
        return health_goal
    combined = f"{action or ''} {hypothesis or ''}"
    if health_metric == "fat_ratio":
        m = re.search(r'(\d+(?:\.\d+)?)\s*%', combined)
        if not m:
            return None
        pct = float(m.group(1))
        return pct if 1 <= pct <= 60 else None
    if health_metric == "weight":
        m = re.search(r'([\d,]+(?:\.\d+)?)\s*(?:lbs?|kgs?)\b', combined, re.I)
        if not m:
            return None
        val = float(m.group(1).replace(",", ""))
        return val if 30 <= val <= 600 else None
    return None


def _generate_experiment(
    correlations: list[dict], db: Session, today: date | None = None,
    tz_offset_minutes: int = 0,
) -> models.HealthExperiment:
    """Generate a new experiment via LLM, persist to health_experiments table.

    `today` should be the caller's client-local date (deps.local_date(request)) -- it
    becomes the new experiment's started_on, a rolling anchor (not tied to any ISO
    calendar week), so a replacement generated right after a mid-window dismiss/skip
    gets a genuine, undiluted duration_days window starting from that exact moment.
    Optional/defaults to server-UTC date.today() only so existing callers/tests that
    don't care about day-level precision don't all need updating. `tz_offset_minutes`
    is likewise the caller's deps.utc_offset_minutes(request), threaded through to
    _established_habits so its Habit.created_at (a UTC instant) comparison against
    `today` (local) is correct."""
    today = today or date.today()

    # Guard against concurrent generation: re-check inside the session before inserting.
    # Matching on status alone, not a week/window check -- at most one experiment is
    # ever active at a time (enforced by a partial unique index on status='active'), so
    # there's nothing else an active row could be other than "the current one."
    existing = db.query(models.HealthExperiment).filter_by(status="active").first()
    if existing:
        return existing

    enabled_categories = _enabled_experiment_categories(db)

    correlations = [c for c in correlations if c.get("factor_key") not in _UNSUPPORTED_EXPERIMENT_FACTOR_KEYS]
    if "activity" not in enabled_categories:
        correlations = [c for c in correlations if c.get("factor_key") not in _ACTIVITY_FACTOR_KEYS]

    if not correlations:
        exp = models.HealthExperiment(
            started_on=today.isoformat(),
            text="Keep logging your health data to unlock personalised experiments. You need at least 3 weeks of data.",
            hypothesis=None,
            action=None,
            habit_id=None,
        )
        db.add(exp)
        db.flush()
        db.commit()
        return exp

    lines = [
        f"{c['factor']} vs {c['outcome']}: r={c['r']:+.2f}, p={c['p']:.3f} (n={c['n']})"
        for c in correlations[:6]
    ]

    recent = _recent_experiments(db)
    established_habits = (
        _established_habits(db, today, tz_offset_minutes=tz_offset_minutes)
        if "habits" in enabled_categories else []
    )
    established_workouts = (
        _established_workouts(db, today) if "activity" in enabled_categories else []
    )
    established_workouts_by_type = {w["type"]: w for w in established_workouts}
    established_foods = (
        _established_foods(db, today) if "diet" in enabled_categories else []
    )
    established_foods_by_name = {f["name"]: f for f in established_foods}

    last_week_win = _last_week_win(db)
    if last_week_win:
        identity = _routine_identity(last_week_win)
        if identity and _ROUTINE_CATEGORY_TO_EXPERIMENT_CATEGORY.get(identity[0]) not in enabled_categories:
            last_week_win = None
    top_winner = (
        None if last_week_win
        else _top_past_winner(db, enabled_categories=enabled_categories)
    )
    neglected_category = (
        _neglected_workout_category(established_workouts)
        if "activity" in enabled_categories else None
    )

    user_parts = ["Correlation data:"] + lines
    disabled_categories = set(EXPERIMENT_CATEGORIES) - enabled_categories
    if disabled_categories:
        user_parts.append(
            "\nDisabled by user preference this week -- do NOT propose an experiment in "
            + ", ".join(sorted(disabled_categories))
            + ":"
        )
        if "activity" in disabled_categories:
            user_parts.append('- "activity" = any health_metric target, or routine_type="workout"')
        if "diet" in disabled_categories:
            user_parts.append('- "diet" = routine_type="food" or routine_type="food_increase"')
        if "habits" in disabled_categories:
            user_parts.append(
                '- "habits" = routine_type="habit", UNLESS it is specifically fulfilling '
                "the missing-category note below (that one stays allowed even if habits "
                "are otherwise disabled, since it's really an activity suggestion)"
            )
    if last_week_win:
        user_parts.append(
            "\nLast week's experiment succeeded (trended better than baseline) -- "
            "strongly prefer proposing a BIGGER version of this SAME routine this week "
            "over switching to something unrelated:"
        )
        user_parts.append(f"- {_format_recent_experiment(last_week_win)}")
    elif top_winner:
        plural = "s" if top_winner["n"] != 1 else ""
        user_parts.append(
            "\nWorth revisiting -- trended positive across past attempts, not tried "
            "again recently; consider proposing it again instead of something novel:"
        )
        user_parts.append(
            f'- {top_winner["category"]}: "{top_winner["label"]}" '
            f'({top_winner["n"]} week{plural} tried, trended better each time)'
        )
    if recent:
        user_parts.append(
            "\nRecently tried experiments (avoid repeating; propose something meaningfully different):"
        )
        user_parts.extend(f"- {_format_recent_experiment(r)}" for r in recent)
    if established_habits or established_workouts:
        user_parts.append(
            "\nEstablished routines you could propose an incremental change to instead of a fresh goal:"
        )
        for h in established_habits:
            user_parts.append(f'- Habit "{h["name"]}" — done {round(h["completion_rate"] * 100)}% of days recently')
        for w in established_workouts:
            unit_part = f" {w['unit']}" if w["unit"] else ""
            user_parts.append(
                f'- Workout type "{w["type"]}" — {w["sessions_per_week"]}x/week, avg {w["avg_value"]}{unit_part}'
            )
    if neglected_category:
        user_parts.append(
            f'\nNo established {neglected_category} activity among the routines above, while the '
            f'other category is established -- consider proposing a brand-new {neglected_category} '
            'habit this week (routine_type="habit") instead of only scaling up what already exists:'
        )
        user_parts.append(f'- Missing category: {neglected_category}')
    if established_foods:
        user_parts.append(
            "\nFrequently eaten foods you could propose reducing or eliminating instead of a fresh goal:"
        )
        for f in established_foods:
            user_parts.append(f'- Food "{f["name"]}" — eaten ~{f["days_per_week"]}x/week')
    user_content = "\n".join(user_parts)

    try:
        client = llm_client()
        resp = client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": _EXPERIMENT_SYSTEM},
                {"role": "user",   "content": user_content},
            ],
            max_tokens=600,
            **reasoning_kwargs(),
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content.strip()
        llm_data = json.loads(raw)
        text           = llm_data.get("text", "")
        hypothesis     = llm_data.get("hypothesis")
        action         = _strip_redundant_action_duration(llm_data.get("action"))
        health_metric = llm_data.get("health_metric") or None
        health_goal   = llm_data.get("health_goal")
        if health_goal is not None:
            try:
                health_goal = float(health_goal)
            except (TypeError, ValueError):
                health_goal = None
        if health_metric not in ("steps", "fat_ratio", "weight", None):
            health_metric = None
            health_goal = None

        # Routine-based experiment fields -- an alternative to health_metric/
        # health_goal, never both at once. routine_type explicitly signals
        # intent, so it wins the tie-break if the LLM (against instructions)
        # set both. workout_type/food_name must exactly match an established
        # routine/food -- anything else is discarded rather than trusted, same
        # defensive validation style already used for health_metric above.
        routine_type = llm_data.get("routine_type")
        workout_type = llm_data.get("workout_type") or None
        workout_target_value = llm_data.get("workout_target_value")
        if workout_target_value is not None:
            try:
                workout_target_value = float(workout_target_value)
            except (TypeError, ValueError):
                workout_target_value = None

        food_name = llm_data.get("food_name") or None
        if food_name:
            food_name = food_name.strip().lower()
        food_target_frequency = llm_data.get("food_target_frequency")
        if food_target_frequency is not None:
            try:
                food_target_frequency = float(food_target_frequency)
            except (TypeError, ValueError):
                food_target_frequency = None
        food_baseline_frequency = None

        food_increase_name = llm_data.get("food_increase_name") or None
        if food_increase_name:
            food_increase_name = food_increase_name.strip().lower()
        food_increase_target = llm_data.get("food_increase_target")
        if food_increase_target is not None:
            try:
                food_increase_target = float(food_increase_target)
            except (TypeError, ValueError):
                food_increase_target = None
            # A daily quantity, not a weekly total (see _EXPERIMENT_SYSTEM) -- a target
            # outside 1-10 isn't a sane amount of a single food/drink item to eat in one
            # day, so discard rather than trust it (same defensive style as
            # workout_type/food_name above).
            if food_increase_target is not None and not (1 <= food_increase_target <= 10):
                food_increase_target = None

        if (routine_type == "workout" and workout_type in established_workouts_by_type
                and workout_target_value is not None):
            health_metric = None
            health_goal = None
            workout_unit = established_workouts_by_type[workout_type]["unit"]
            food_name = None
            food_target_frequency = None
            food_increase_name = None
            food_increase_target = None
        elif (routine_type == "food" and food_name in established_foods_by_name
                and food_target_frequency is not None):
            health_metric = None
            health_goal = None
            workout_type = None
            workout_target_value = None
            workout_unit = None
            food_baseline_frequency = established_foods_by_name[food_name]["days_per_week"]
            food_increase_name = None
            food_increase_target = None
        elif (routine_type == "food_increase" and food_increase_name
                and food_increase_target is not None):
            health_metric = None
            health_goal = None
            workout_type = None
            workout_target_value = None
            workout_unit = None
            food_name = None
            food_target_frequency = None
        else:
            workout_type = None
            workout_target_value = None
            workout_unit = None
            food_name = None
            food_target_frequency = None
            food_increase_name = None
            food_increase_target = None
            if routine_type == "habit":
                # No structured field for habit-routine experiments -- the
                # established habit was just prompt context, not a hard link.
                health_metric = None
                health_goal = None

        # Don't repeat the same food subject back-to-back -- checked against ALL of
        # `recent` (not just recent[0]), and across BOTH directions (food_name reduction
        # and food_increase_name increase alike). A real live bug: the two directions
        # used to be checked independently against only the single most recent
        # experiment, so the LLM could cycle "increase protein bar" -> skip -> "decrease
        # protein bar" -> skip -> "increase protein bar" forever, since neither check
        # ever saw the other direction's field, and a repeat two skips back (not just
        # one) was invisible to either. Unlike workout/health-metric targets (nudged
        # upward via _nudge_if_near_duplicate below), there's no natural "nudge"
        # direction for a food count -- an increase target doesn't scale smoothly into a
        # reduction target or vice versa -- so just drop it rather than silently repeat,
        # deterministically, regardless of whether the LLM actually followed the "avoid
        # repeating" prompt instruction.
        recent_food_subjects = {
            name for r in recent for name in (r.food_name, r.food_increase_name) if name
        }
        if food_name and food_name in recent_food_subjects:
            food_name = None
            food_target_frequency = None
            food_baseline_frequency = None
        if food_increase_name and food_increase_name in recent_food_subjects:
            food_increase_name = None
            food_increase_target = None

        health_metric, health_goal = _mine_step_goal_from_text(
            db, today, routine_type, action, hypothesis, health_metric, health_goal,
        )

        # fat_ratio/weight counterpart to the steps mining/null-guard just above -- see
        # _mine_absolute_metric_goal_from_text's docstring.
        if health_metric in ("fat_ratio", "weight") and health_goal is None:
            health_goal = _mine_absolute_metric_goal_from_text(
                action, hypothesis, health_metric, health_goal,
            )
            if health_goal is None:
                health_metric = None

        # Deterministic duplicate-avoidance backstop, regardless of whether the
        # LLM actually followed the "avoid repeating" prompt instruction above.
        health_goal, workout_target_value = _nudge_if_near_duplicate(
            health_metric, health_goal, workout_type, workout_target_value,
            recent[0] if recent else None,
        )

        # Defense in depth against the same gap _UNSUPPORTED_EXPERIMENT_FACTOR_KEYS
        # closes above: an LLM can still propose a bare calorie target out of its own
        # general "common sense" rather than only ever reacting to correlation data it
        # was shown -- observed happening in practice even with the explicit prompt
        # prohibition above in place. Raising here (rather than silently nulling fields)
        # deliberately reuses the existing LLM-failure fallback below -- an unsupported
        # suggestion and a genuinely failed generation call both deserve the same safe
        # canned experiment instead of persisting something nobody can act on or verify.
        if _mentions_unsupported_calorie_target(action, hypothesis, health_metric, routine_type):
            raise ValueError(f"LLM proposed an unsupported calorie-target experiment: {action!r}")

        # Generic routine_type="habit" experiments have no structured field to null out a
        # repeat the way food/food_increase/workout do above -- see
        # _is_near_duplicate_habit_action's docstring. Same reasoning as the calorie-target
        # check just above for reusing the raise-into-safe-fallback path rather than
        # persisting a near-identical repeat nobody asked to see again.
        if (routine_type == "habit" and not health_metric and not workout_type
                and not food_name and not food_increase_name
                and _is_near_duplicate_habit_action(action, recent)):
            raise ValueError(f"LLM repeated a recent generic habit experiment: {action!r}")

        # Hard-enforce the "activity" category toggle. Only health_metric needs an
        # explicit check here: routine_type="workout"/"food" are already structurally
        # blocked above whenever "activity"/"diet" is disabled, since
        # established_workouts_by_type/established_foods_by_name are built empty in
        # that case and the branches that persist a real workout_type/food_name both
        # require a match against them -- but health_metric (steps/fat_ratio/weight)
        # has no such established-data gate, and _mine_step_goal_from_text can mine one
        # out of free text independently of anything shown in the prompt, so it's the
        # one path that can still slip a real, trackable experiment through a disabled
        # category without an explicit check.
        if "activity" not in enabled_categories and health_metric is not None:
            raise ValueError(
                f"LLM proposed an 'activity' experiment with that category disabled: {health_metric!r}"
            )

        # food_increase has no established-list gate the way routine_type="food" does
        # (established_foods_by_name built empty when "diet" is disabled) -- it's
        # deliberately allowed to name ANY food, established or not, so it needs its own
        # explicit category check here instead of inheriting one structurally.
        if "diet" not in enabled_categories and food_increase_name is not None:
            raise ValueError(
                f"LLM proposed a 'diet' experiment with that category disabled: {food_increase_name!r}"
            )
    except Exception as e:
        # Was a silent `except Exception: <canned fallback>` with no logging at all -- meant
        # a real, deterministically-repeating failure (see the reasoning_effort/max_tokens
        # comment above) produced this exact canned text on every single regeneration with
        # zero trace in the logs to explain why. Print, don't raise: a broken experiment
        # generation shouldn't break the page.
        print(f"[correlations] experiment generation error: {e}")
        text, hypothesis, action, health_metric, health_goal = _safe_fallback_experiment(
            db, today, enabled_categories,
        )
        routine_type = None
        workout_type = None
        workout_target_value = None
        workout_unit = None
        food_name = None
        food_target_frequency = None
        food_baseline_frequency = None
        food_increase_name = None
        food_increase_target = None

    habit_id = None
    if action:
        # Always create a tracking habit — even for non-Withings experiments it
        # serves as a daily reminder and shows up in the Health & Habits section.
        # Workout-routine experiments get one too -- logging a matching WorkoutEntry
        # auto-checks it via check_habit_for_workout (matches on workout_type against
        # this experiment's row, not on hitting workout_target_value), in addition to
        # checking it off manually like any other habit.
        # Food-elimination experiments also get one, auto-checked via
        # check_food_avoidance_habits (a "did you eat it today" checkbox has no natural
        # manual convention -- you'd have to guess whether checking it means you avoided
        # the food or ate it -- so this one is never manually toggleable, same as a
        # Withings-goal habit).
        # Food-increase experiments get one too, auto-checked via check_habit_for_food
        # the moment a matching FoodEntry is logged (a positive event, so it can react
        # immediately like a workout habit rather than needing the elimination habit's
        # daily absence sweep).
        if len(action) > 60:
            habit_name = f"🧪 {action[:60].rsplit(' ', 1)[0]}…"
        else:
            habit_name = f"🧪 {action}"
        habit = models.Habit(
            name=habit_name,
            health_metric=health_metric,
            health_goal=health_goal,
            food_avoid_name=food_name,
            food_avoid_target=food_target_frequency,
            food_increase_name=food_increase_name,
            food_increase_target=food_increase_target,
        )
        db.add(habit)
        db.flush()
        habit_id = habit.id

    exp = models.HealthExperiment(
        started_on=today.isoformat(),
        text=text,
        hypothesis=hypothesis,
        action=action,
        habit_id=habit_id,
        health_metric=health_metric,
        health_goal=health_goal,
        routine_type=routine_type,
        workout_type=workout_type,
        workout_target_value=workout_target_value,
        workout_unit=workout_unit,
        food_name=food_name,
        food_target_frequency=food_target_frequency,
        food_baseline_frequency=food_baseline_frequency,
        food_increase_name=food_increase_name,
        food_increase_target=food_increase_target,
    )
    db.add(exp)
    db.flush()
    db.commit()
    return exp


def _exp_to_dict(exp: models.HealthExperiment, today: date) -> dict:
    started = date.fromisoformat(exp.started_on)
    ends_on = started + timedelta(days=exp.duration_days)
    days_left = max(0, (ends_on - today).days) if exp.status == "active" else None
    return {
        "id":                   exp.id,
        "started_on":           exp.started_on,
        "duration_days":        exp.duration_days,
        "ends_on":              ends_on.isoformat(),
        "days_left":            days_left,
        "text":                 exp.text,
        "hypothesis":           exp.hypothesis,
        "action":               exp.action,
        "habit_id":             exp.habit_id,
        "health_metric":      exp.health_metric,
        "health_goal":        exp.health_goal,
        "status":               exp.status,
        "created_at":           exp.created_at.isoformat() if exp.created_at else None,
        "dismissed_at":         exp.dismissed_at.isoformat() if exp.dismissed_at else None,
        "habit_completion_rate": exp.habit_completion_rate,
        "weight_delta":         exp.weight_delta,
        "fat_delta":            exp.fat_delta,
        "weight_baseline":      exp.weight_baseline,
        "fat_baseline":         exp.fat_baseline,
        "workout_type":            exp.workout_type,
        "workout_target_value":    exp.workout_target_value,
        "workout_unit":            exp.workout_unit,
        "workout_baseline_avg":    exp.workout_baseline_avg,
        "workout_experiment_avg":  exp.workout_experiment_avg,
        "workout_baseline_n":      exp.workout_baseline_n,
        "workout_experiment_n":    exp.workout_experiment_n,
        "workout_p":               exp.workout_p,
        "workout_baseline_weeks_n":       exp.workout_baseline_weeks_n,
        "food_name":               exp.food_name,
        "food_baseline_frequency": exp.food_baseline_frequency,
        "food_target_frequency":   exp.food_target_frequency,
        "food_experiment_count":   exp.food_experiment_count,
        "food_baseline_weeks_n":   exp.food_baseline_weeks_n,
        "food_increase_name":      exp.food_increase_name,
        "food_increase_target":    exp.food_increase_target,
        "confounds":               json.loads(exp.confounds) if exp.confounds else None,
    }


def _food_present_windows(
    db: Session, food_name: str, candidate_windows: set[str], anchor_start: date,
    duration_days: int, min_days: int = 2,
) -> set[str]:
    """Of the given rolling windows (window_start date strings, see _rolling_obs), which
    ones had `food_name` (exact, case-insensitive) logged on at least `min_days` distinct
    days -- i.e. windows the food was actually part of the regular pattern, not just any
    window in the analysis range regardless of relevance. Used to build a food-elimination
    experiment's baseline from a matched comparison ("what does my trend look like on
    windows I eat this") instead of the generic all-other-windows average every experiment
    type uses by default."""
    if not candidate_windows:
        return set()
    days_by_window: dict[str, set[str]] = {}
    for e in db.query(models.FoodEntry).all():
        if e.name.strip().lower() != food_name:
            continue
        d = str(e.consumed_at)[:10]
        window = _window_for(d, anchor_start, duration_days)
        if window in candidate_windows:
            days_by_window.setdefault(window, set()).add(d)
    return {w for w, days in days_by_window.items() if len(days) >= min_days}


def _workout_present_windows(
    db: Session, workout_type: str, candidate_windows: set[str], anchor_start: date,
    duration_days: int, min_sessions: int = 1,
) -> set[str]:
    """Of the given rolling windows, which ones had `workout_type` logged at least
    `min_sessions` times -- i.e. windows the routine was actually part of the pattern.
    min_sessions defaults to 1 rather than _food_present_windows' 2-distinct-days bar:
    workout logging is typically sparser than food logging (established_workouts itself
    only requires ~0.5 sessions/week on average), so requiring 2+ in a single window would
    exclude most legitimately-established routines."""
    if not candidate_windows:
        return set()
    sessions_by_window: dict[str, int] = {}
    for e in db.query(models.WorkoutEntry).filter(models.WorkoutEntry.type == workout_type).all():
        d = str(e.logged_at)[:10]
        window = _window_for(d, anchor_start, duration_days)
        if window in candidate_windows:
            sessions_by_window[window] = sessions_by_window.get(window, 0) + 1
    return {w for w, n in sessions_by_window.items() if n >= min_sessions}


def _matched_baseline(weight_rows: list[dict], fat_rows: list[dict], present_windows: set[str], exp_window: str):
    """Weight/fat baseline (mean delta_per_day) computed from `present_windows` only -- the
    shared "matched comparison instead of an unmatched all-other-windows average" logic
    behind both the food-elimination and workout-routine outcomes, which only differ in how
    "present" is defined (food name vs. workout type). Returns (weight_baseline,
    fat_baseline, windows_n) -- all None if fewer than 2 present windows exist (one window
    isn't a baseline, it's a single data point); the caller keeps whatever generic baseline
    it already had in that case.

    The confound check that used to live in this function is now _confound_summary below --
    pulled out because it applies the same way regardless of whether a matched baseline was
    even found (habit experiments never have one, but still get a confound check against the
    generic all-other-windows set)."""
    if len(present_windows) < 2:
        return None, None, None

    present_weight = [r["delta_per_day"] for r in weight_rows if r["window_start"] in present_windows]
    present_fat = [r["delta_per_day"] for r in fat_rows if r["window_start"] in present_windows]
    weight_baseline = round(sum(present_weight) / len(present_weight), 6) if present_weight else None
    fat_baseline = round(sum(present_fat) / len(present_fat), 6) if present_fat else None

    return weight_baseline, fat_baseline, len(present_windows)


_CONFOUND_VARS = ("avg_calories", "avg_steps")


def _confound_summary(weight_rows: list[dict], fat_rows: list[dict], baseline_windows: set[str],
                       exp_window: str) -> dict:
    """One-variable-at-a-time confound check against every variable in _CONFOUND_VARS:
    average value across baseline_windows vs. the experiment's own window, for whichever
    variables have data in both. Not a substitute for a real multivariate model -- the
    ~12-13 weeks of paired data this app typically has doesn't support one (see
    PRODUCT_NOTES.md) -- this is the cheap, honest middle step: surface the most obvious
    rival explanations rather than silently crediting whatever the experiment was actually
    about.

    baseline_windows is whatever comparison set the caller already has -- the food/workout
    matched present-windows when one was found, or the same generic all-other-windows set
    used for weight_baseline/fat_baseline otherwise (the only option for a habit
    experiment, whose tracking habit is always freshly created for that one window with no
    prior history of its own). Returns {} if nothing is computable; a variable is only
    included when both a baseline and an experiment-window value exist for it."""
    result = {}
    for var in _CONFOUND_VARS:
        by_window = {
            r["window_start"]: r[var] for r in weight_rows + fat_rows
            if r.get(var) is not None
        }
        baseline_values = [by_window[w] for w in baseline_windows if w in by_window]
        if not baseline_values or exp_window not in by_window:
            continue
        result[var] = {
            "baseline": round(sum(baseline_values) / len(baseline_values), 1),
            "experiment": round(by_window[exp_window], 1),
        }
    return result


def _record_outcome(
    exp: models.HealthExperiment, db: Session, today: date, tz_offset_minutes: int = 0,
) -> None:
    """Fill outcome fields on exp using the experiment's own rolling window of health
    data -- [started_on, started_on + duration_days), NOT a calendar week. Every window
    below is prorated to `elapsed_days` (how many days have actually passed since
    started_on, capped at duration_days) rather than always assuming the full duration --
    the direct fix for the bug that motivated this whole rework: a mid-window dismiss/skip
    used to still get judged against a fixed 7-day denominator regardless of how many days
    it actually got to run."""
    started = date.fromisoformat(exp.started_on)
    elapsed_days = min(today, started + timedelta(days=exp.duration_days)) - started
    elapsed_days = elapsed_days.days
    exp_end = (started + timedelta(days=elapsed_days)).isoformat()
    exp_start = exp.started_on

    weight_rows, fat_rows = _rolling_obs(db, today, started, exp.duration_days)

    def find_window(rows, window_start):
        for row in rows:
            if row["window_start"] == window_start:
                return row["delta_per_day"]
        return None

    exp.weight_delta = find_window(weight_rows, exp.started_on)
    exp.fat_delta    = find_window(fat_rows,    exp.started_on)

    # Baseline: mean of all OTHER windows
    other_windows = {r["window_start"] for r in weight_rows if r["window_start"] != exp.started_on} | \
                    {r["window_start"] for r in fat_rows    if r["window_start"] != exp.started_on}
    other_weight = [r["delta_per_day"] for r in weight_rows if r["window_start"] in other_windows]
    other_fat    = [r["delta_per_day"] for r in fat_rows    if r["window_start"] in other_windows]
    exp.weight_baseline = round(sum(other_weight) / len(other_weight), 6) if other_weight else None
    exp.fat_baseline    = round(sum(other_fat)    / len(other_fat),    6) if other_fat    else None

    # Confound check (avg_calories, avg_steps): defaults to the generic all-other-windows
    # set above -- the only option for a habit experiment, whose tracking habit is always
    # freshly created for that one window with no prior history to match against.
    # Overridden below to the matched present-windows set for food/workout experiments
    # when one was found, same as weight_baseline/fat_baseline are.
    confound_baseline_windows = other_windows

    # Habit completion rate during the experiment's own elapsed days -- prorated to
    # `elapsed_days`, not a hardcoded 7, so a window ended early (dismissed/skipped before
    # its full duration) is judged on the days it actually had, not penalized for days it
    # never got to run. Trip days are excluded from both sides (not just the denominator)
    # -- same "not a miss" treatment streak.py already gives trip days for habit streaks
    # generally, applied consistently here. Excluding trip days from only the denominator
    # would let a completion logged during a trip push the rate above 1.0.
    if exp.habit_id:
        dates = [(started + timedelta(days=i)).isoformat() for i in range(elapsed_days)]
        trip_days = get_trip_date_set(db, today)
        eligible_dates = [d for d in dates if d not in trip_days]
        completed_days = (
            db.query(models.HabitCompletion)
            .filter(
                models.HabitCompletion.habit_id == exp.habit_id,
                models.HabitCompletion.date.in_(eligible_dates),
            )
            .count()
        )
        exp.habit_completion_rate = (
            round(completed_days / len(eligible_dates), 3) if eligible_dates else None
        )

    # Workout-routine outcome: a genuine before/after comparison with a real
    # p-value, using the exact same ttest_ind/unequal-variance pattern
    # _compute_segments already uses for the weight/fat correlation segments
    # -- not a new statistical concept, just applied to a new data source.
    if exp.workout_type:
        # 8 prior windows, scaling the old hardcoded "8 prior weeks = 56 days" by
        # duration_days instead -- identical result today (8*7=56), but no longer
        # forecloses a future variable-duration experiment.
        baseline_start = (started - timedelta(days=8 * exp.duration_days)).isoformat()

        exp_samples = [
            e.value for e in db.query(models.WorkoutEntry).filter(
                models.WorkoutEntry.type == exp.workout_type,
                models.WorkoutEntry.value.isnot(None),
                models.WorkoutEntry.logged_at >= exp_start,
                models.WorkoutEntry.logged_at < exp_end,
            ).all()
        ]
        baseline_samples = [
            e.value for e in db.query(models.WorkoutEntry).filter(
                models.WorkoutEntry.type == exp.workout_type,
                models.WorkoutEntry.value.isnot(None),
                models.WorkoutEntry.logged_at >= baseline_start,
                models.WorkoutEntry.logged_at < exp_start,
            ).all()
        ]

        exp.workout_experiment_n = len(exp_samples)
        exp.workout_baseline_n = len(baseline_samples)
        exp.workout_experiment_avg = round(sum(exp_samples) / len(exp_samples), 3) if exp_samples else None
        exp.workout_baseline_avg = round(sum(baseline_samples) / len(baseline_samples), 3) if baseline_samples else None

        exp.workout_p = None
        if len(exp_samples) >= 2 and len(baseline_samples) >= 2:
            try:
                result = ttest_ind(exp_samples, baseline_samples, equal_var=False)
                exp.workout_p = round(float(result.pvalue), 4)
            except Exception:
                pass

        # Matched weight/fat baseline -- same concept as the food-elimination override
        # below, applied to windows this workout type was actually being logged instead
        # of windows this food was actually being eaten. Also becomes the confound-check
        # baseline (set below) when found, in place of the generic all-other-windows set.
        workout_present_windows = _workout_present_windows(
            db, exp.workout_type, other_windows, started, exp.duration_days,
        )
        w_base, f_base, windows_n = _matched_baseline(weight_rows, fat_rows, workout_present_windows, exp.started_on)
        if w_base is not None:
            exp.weight_baseline = w_base
        if f_base is not None:
            exp.fat_baseline = f_base
        exp.workout_baseline_weeks_n = windows_n
        if windows_n:
            confound_baseline_windows = workout_present_windows

    # Food-elimination outcome: adherence is a plain count, not a t-test --
    # there's no natural per-window sample the way individual WorkoutEntry
    # sessions provide one for the workout case above (this is a single
    # experiment window, not a series of sessions within it).
    if exp.food_name:
        matching = [
            e for e in db.query(models.FoodEntry).filter(
                models.FoodEntry.consumed_at >= exp_start,
                models.FoodEntry.consumed_at < exp_end,
            ).all()
            if e.name.strip().lower() == exp.food_name
        ]
        exp.food_experiment_count = len(matching)

        # Override the generic all-other-windows weight/fat baseline (set
        # above) with a matched comparison: windows this food was ACTUALLY
        # present at a regular clip, vs. the window it was cut. A comparison
        # against windows that had nothing to do with this food is weaker
        # evidence than comparing against windows the food was actually part
        # of the pattern. Falls back to the generic baseline (already set)
        # when fewer than 2 such windows exist -- one window isn't a baseline,
        # it's a single data point.
        present_windows = _food_present_windows(
            db, exp.food_name, other_windows, started, exp.duration_days,
        )
        w_base, f_base, windows_n = _matched_baseline(weight_rows, fat_rows, present_windows, exp.started_on)
        if w_base is not None:
            exp.weight_baseline = w_base
        if f_base is not None:
            exp.fat_baseline = f_base
        exp.food_baseline_weeks_n = windows_n
        if windows_n:
            confound_baseline_windows = present_windows

    exp.confounds = json.dumps(confounds) if (confounds := _confound_summary(
        weight_rows, fat_rows, confound_baseline_windows, exp.started_on
    )) else None


# ── Routine summary: which real-world routines actually helped ─────────────────

# Same threshold experimentVerdict (HealthPage.jsx) already uses to call a weight/fat
# delta-vs-baseline "better"/"worse" rather than noise -- kept in lockstep so a routine's
# aggregate verdict here can never disagree with what its own dismissed experiments'
# individual verdict badges already say.
_ROUTINE_EFFECT_THRESHOLD = 0.002


def _routine_identity(exp: models.HealthExperiment) -> tuple[str, str] | None:
    """What real-world routine this experiment tested, as a stable (category, label) key
    to group repeated attempts under -- or None if there's no stable identity to group by.
    Deliberately excludes habit-routine experiments (routine_type == "habit"): unlike the
    other three types, they have no persisted, matchable identity -- the LLM-generated
    action text varies every time even for "the same" habit, and the established habit
    itself is only prompt context at generation time (see _generate_experiment), not a
    stored link this function could group on."""
    if exp.health_metric:
        return ("metric", exp.health_metric)
    if exp.workout_type:
        return ("workout", exp.workout_type)
    if exp.food_name:
        return ("food", exp.food_name)
    return None


def _routine_adhered(exp: models.HealthExperiment) -> bool | None:
    """Was this experiment actually followed closely enough that week to credit any
    weight/fat effect to it, rather than to chance? Mirrors HealthPage.jsx's existing
    foodAdhered/workoutAdhered gating exactly, so the routine summary and the per-
    experiment verdict badge never disagree about which weeks "count." Metric-type
    experiments use their own linked habit's completion rate as the adherence signal --
    auto-checked server-side from the real Withings goal being met (see
    withings.auto_check_habits_for_date), so if anything it's a MORE reliable signal than
    food/workout's proxies, not a weaker one. Returns None when there isn't enough data
    to judge either way (excluded from the summary, same as "not enough adherence to
    judge" already means for a single experiment's own verdict)."""
    if exp.food_name is not None:
        if exp.food_baseline_frequency is None or exp.food_experiment_count is None:
            return None
        return exp.food_experiment_count <= exp.food_baseline_frequency / 2
    if exp.workout_type is not None:
        if exp.workout_baseline_avg is None or exp.workout_experiment_avg is None:
            return None
        if exp.workout_p is not None and exp.workout_p < 0.05:
            return True
        if exp.workout_target_value is not None and exp.workout_experiment_avg >= exp.workout_target_value:
            return True
        return False
    if exp.health_metric is not None:
        if exp.habit_completion_rate is None:
            return None
        return exp.habit_completion_rate >= 0.5
    return None


def _routine_effect(exp: models.HealthExperiment) -> float | None:
    """Weight/fat delta-vs-baseline, averaged across whichever of the two exist --
    negative means the week trended better than usual (lower weight/body fat), positive
    means worse. Identical calc to HealthPage.jsx's experimentVerdict, reused here (in
    spirit -- can't literally share code across languages) so a routine's aggregate
    verdict can never contradict what a single dismissed experiment's own badge says."""
    diffs = []
    if exp.weight_delta is not None and exp.weight_baseline is not None:
        diffs.append(exp.weight_delta - exp.weight_baseline)
    if exp.fat_delta is not None and exp.fat_baseline is not None:
        diffs.append(exp.fat_delta - exp.fat_baseline)
    if not diffs:
        return None
    return sum(diffs) / len(diffs)


def get_routine_summary(db: Session) -> list[dict]:
    """Aggregate every dismissed experiment with a stable routine identity (a Withings
    metric, a workout type, or a food) into a per-routine leaderboard: of the weeks you
    actually stuck with each one, how did they compare to your normal baseline? Built to
    answer the actual question this feature exists for -- not just "did this specific
    week look different" but "which routines are worth prioritizing" -- so a routine
    tried more than once shows its full track record, not just its most recent result.

    Only adhered weeks count (see _routine_adhered) -- a routine you never actually
    followed through on doesn't get credited or blamed for that week's numbers. Sample
    sizes here are typically tiny (n=1 or 2 is normal, not a bug) -- the verdict field is
    a plain-language summary of direction and consistency, not a claim of statistical
    significance the way workout_p is for a single experiment."""
    experiments = (
        db.query(models.HealthExperiment)
        .filter(models.HealthExperiment.status == "dismissed")
        .all()
    )
    groups: dict[tuple[str, str], list[float]] = {}
    for exp in experiments:
        identity = _routine_identity(exp)
        if identity is None:
            continue
        if _routine_adhered(exp) is not True:
            continue
        effect = _routine_effect(exp)
        if effect is None:
            continue
        groups.setdefault(identity, []).append(effect)

    results = []
    for (category, label), effects in groups.items():
        n = len(effects)
        avg_effect = sum(effects) / n
        better_weeks = sum(1 for e in effects if e < -_ROUTINE_EFFECT_THRESHOLD)
        worse_weeks = sum(1 for e in effects if e > _ROUTINE_EFFECT_THRESHOLD)
        neutral_weeks = n - better_weeks - worse_weeks
        if better_weeks and not worse_weeks:
            verdict = "positive"
        elif worse_weeks and not better_weeks:
            verdict = "negative"
        elif better_weeks and worse_weeks:
            verdict = "mixed"
        else:
            verdict = "inconclusive"
        results.append({
            "category": category,
            "label": label,
            "n": n,
            "better_weeks": better_weeks,
            "worse_weeks": worse_weeks,
            "neutral_weeks": neutral_weeks,
            "avg_effect": round(avg_effect, 6),
            "verdict": verdict,
        })

    # Strongest, most consistent positive signal first -- surfaces "what to prioritize"
    # at the top, then mixed, then inconclusive, negative last.
    _verdict_rank = {"positive": 0, "mixed": 1, "inconclusive": 2, "negative": 3}
    results.sort(key=lambda r: (_verdict_rank[r["verdict"]], r["avg_effect"]))
    return results


def _last_week_win(db: Session) -> models.HealthExperiment | None:
    """The single most recently DISMISSED experiment, if it was both adhered-to and
    trended better than baseline -- a candidate for proposing a bigger version of the
    SAME routine this week instead of switching to something unrelated (see
    _EXPERIMENT_SYSTEM's continuation guidance). Reuses the exact adherence/effect
    definitions get_routine_summary's leaderboard uses, just applied to one experiment
    rather than aggregated across many, so "last week won" can never disagree with what
    the leaderboard would eventually say about the same week."""
    recent = _recent_experiments(db, limit=1)
    if not recent or recent[0].status != "dismissed":
        return None
    exp = recent[0]
    if _routine_identity(exp) is None:
        return None
    if _routine_adhered(exp) is not True:
        return None
    effect = _routine_effect(exp)
    if effect is None or not (effect < -_ROUTINE_EFFECT_THRESHOLD):
        return None
    return exp


def _top_past_winner(
    db: Session, exclude_recent: int = 4, enabled_categories: set[str] | None = None,
) -> dict | None:
    """The strongest-trending-positive routine from the full dismissed-experiment
    history (get_routine_summary's leaderboard) that hasn't been tried again in the last
    `exclude_recent` experiments -- a candidate for "revisit a known winner" instead of
    always proposing something novel (see _EXPERIMENT_SYSTEM's revisit guidance). None
    if there's no eligible positive-verdict routine.

    `enabled_categories` (the user-facing activity/diet/habits set, not
    _routine_identity's internal metric/workout/food labels) skips PAST a winner in a
    disabled category to the next-best one, rather than the caller discarding the whole
    result just because the single top winner happened to be disallowed -- None/omitted
    means no category filtering, for standalone callers/tests."""
    summary = get_routine_summary(db)
    recent_identities = {
        identity for exp in _recent_experiments(db, limit=exclude_recent)
        if (identity := _routine_identity(exp)) is not None
    }
    for routine in summary:
        if routine["verdict"] != "positive":
            continue
        if (routine["category"], routine["label"]) in recent_identities:
            continue
        if (enabled_categories is not None
                and _ROUTINE_CATEGORY_TO_EXPERIMENT_CATEGORY.get(routine["category"]) not in enabled_categories):
            continue
        return routine
    return None


# ── Migration: AppSetting → table ────────────────────────────────────────────

def _migrate_appsetting(db: Session) -> Optional[models.HealthExperiment]:
    """One-time migration of the old AppSetting-backed experiment to the table. The
    "health_experiment" key is a frozen historical artifact being retired by this very
    migration -- it has no app_setting_keys.py constant because it's not a live setting,
    just the thing being read once and deleted."""
    settings = Settings(db)
    raw = settings.get("health_experiment")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        # This JSON blob was written by code that predates the health_metric/
        # health_goal rename -- it's a frozen historical format, so it must be
        # read back with its original key names regardless of what the live
        # model calls them now.
        exp = models.HealthExperiment(
            started_on=_week_start(data.get("week") or _current_isoweek()).isoformat(),
            text=data.get("text", ""),
            hypothesis=data.get("hypothesis"),
            action=data.get("action"),
            habit_id=data.get("habit_id"),
            health_metric=data.get("withings_metric"),
            health_goal=data.get("withings_goal"),
            created_at=datetime.fromisoformat(data["created_at"]) if data.get("created_at") else datetime.now(timezone.utc),
        )
        db.add(exp)
        settings.delete("health_experiment")
        db.flush()
        db.commit()
        return exp
    except Exception:
        return None


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/api/health/correlations")
def get_health_correlations(request: Request, db: Session = Depends(get_db)):
    today = local_date(request)
    weight_obs, fat_obs, hydration_obs = _load_weekly_obs(db, today, tz_offset_minutes=utc_offset_minutes(request))

    if not weight_obs and not fat_obs and not hydration_obs:
        return {
            "correlations": [],
            "segments": [],
            "summary": "Not enough weekly data yet — keep logging to enable correlation analysis.",
            "weight_n": 0,
            "fat_n": 0,
            "hydration_n": 0,
        }

    correlations = _compute_correlations(weight_obs, fat_obs, hydration_obs)
    segments     = _compute_segments(weight_obs, fat_obs, hydration_obs)

    return {
        "correlations": correlations,
        "segments":     segments,
        "summary":      _llm_summary(correlations),
        "weight_n":     len(weight_obs),
        "fat_n":        len(fat_obs),
        "hydration_n":  len(hydration_obs),
    }


def auto_expire_stale_experiments(db: Session, today: date, tz_offset_minutes: int = 0) -> None:
    """Archive habits and dismiss any active experiment whose rolling window has elapsed
    (today is duration_days or more past started_on).

    Called automatically when the frontend fetches the current experiment so that
    rollover cleanup happens even when the user never clicks 'Dismiss & generate new'.
    """
    stale = db.query(models.HealthExperiment).filter_by(status="active").all()
    for exp in stale:
        started = date.fromisoformat(exp.started_on)
        if (today - started).days < exp.duration_days:
            continue
        _record_outcome(exp, db, today, tz_offset_minutes)
        exp.status       = "dismissed"
        exp.dismissed_at = datetime.now(timezone.utc)
        if exp.habit_id:
            habit = db.query(models.Habit).filter_by(id=exp.habit_id).first()
            if habit and not habit.archived:
                habit.archived    = True
                habit.archived_at = datetime.now(timezone.utc)
    db.commit()


def get_or_generate_active_experiment(db: Session, today: date, tz_offset: int) -> models.HealthExperiment:
    """Return the active experiment, generating one if needed. Factored out of
    get_health_experiment so telegram.scheduler's hourly check_new_experiment can run
    the exact same rollover + generation logic server-side, headlessly -- that's what
    makes a new experiment show up on Today without anyone having visited the Health
    page first, which is what used to trigger this generation path exclusively."""
    # Auto-check food-elimination habits for any trailing day the target food went
    # unlogged, before the rollover cleanup below potentially archives one -- see
    # check_food_avoidance_habits' docstring for why this can't be triggered from a
    # food-log write the way workout habits react to a WorkoutEntry.
    check_food_avoidance_habits(db, today)

    # Archive habits and expire any active experiment whose window has elapsed, so
    # rollover cleanup happens automatically (not just on explicit dismiss/skip).
    auto_expire_stale_experiments(db, today, tz_offset)

    exp = db.query(models.HealthExperiment).filter_by(status="active").first()
    if exp:
        return exp

    # Generate a new experiment -- deliberately weight/fat only (no hydration_obs): experiment
    # generation proposes a routine to change and evaluates it against weight/fat, and isn't
    # scoped to consider water-weight as a target outcome (see _load_weekly_obs's docstring).
    weight_obs, fat_obs, _hydration_obs = _load_weekly_obs(db, today, tz_offset_minutes=tz_offset)
    correlations = _compute_correlations(weight_obs, fat_obs) if (weight_obs or fat_obs) else []
    try:
        return _generate_experiment(correlations, db, today, tz_offset)
    except IntegrityError:
        # _generate_experiment's own re-check (status="active" immediately before insert)
        # only protects against a caller that read stale state -- it can't protect against
        # two callers that both pass the re-check before either commits (the hourly
        # telegram.scheduler.check_new_experiment tick landing at the same moment as a
        # Health-page visit, say). The partial unique index on status="active" is what
        # actually prevents a second active row from existing; this just means the loser of
        # that race gets here instead of crashing -- the winner's row is already committed,
        # so re-querying for it is always correct, never another miss.
        db.rollback()
        return db.query(models.HealthExperiment).filter_by(status="active").first()


@router.get("/api/health/experiment")
def get_health_experiment(request: Request, db: Session = Depends(get_db)):
    """Return the active experiment, generating one if needed."""
    today = local_date(request)
    tz_offset = utc_offset_minutes(request)
    exp = get_or_generate_active_experiment(db, today, tz_offset)
    return _exp_to_dict(exp, today)


@router.delete("/api/health/experiment")
def dismiss_health_experiment(request: Request, db: Session = Depends(get_db)):
    """Dismiss the active experiment, recording outcome metrics."""
    today = local_date(request)
    exp = db.query(models.HealthExperiment).filter_by(status="active").first()
    if exp:
        _record_outcome(exp, db, today, utc_offset_minutes(request))
        exp.status       = "dismissed"
        exp.dismissed_at = datetime.now(timezone.utc)

        # Archive linked habit
        if exp.habit_id:
            habit = db.query(models.Habit).filter_by(id=exp.habit_id).first()
            if habit and not habit.archived:
                habit.archived    = True
                habit.archived_at = datetime.now(timezone.utc)

        db.commit()
    return {"ok": True}


@router.post("/api/health/experiment/skip")
def skip_health_experiment(request: Request, db: Session = Depends(get_db)):
    """End the active experiment WITHOUT recording an outcome -- for when the user never
    engaged with it at all, so it shouldn't score a (likely near-zero-signal) data point
    into the What's Working leaderboard or the last-week-win continuation chain. The
    linked habit is still archived (it's now pointless to keep tracking), exactly like
    dismiss -- only the outcome-scoring step is skipped. A "skipped" status gets that
    leaderboard/chain exclusion for free: get_routine_summary and _last_week_win both
    already filter on status == "dismissed" specifically, so a skipped row is invisible
    to both without any extra filtering logic."""
    exp = db.query(models.HealthExperiment).filter_by(status="active").first()
    if exp:
        exp.status       = "skipped"
        exp.dismissed_at = datetime.now(timezone.utc)  # "when this experiment stopped
                                                         # being active" -- accurate for
                                                         # both dismissed and skipped rows

        if exp.habit_id:
            habit = db.query(models.Habit).filter_by(id=exp.habit_id).first()
            if habit and not habit.archived:
                habit.archived    = True
                habit.archived_at = datetime.now(timezone.utc)

        db.commit()
    return {"ok": True}


@router.get("/api/health/experiments")
def get_health_experiments(request: Request, db: Session = Depends(get_db)):
    """Return all past experiments ordered newest first."""
    today = local_date(request)
    exps = (
        db.query(models.HealthExperiment)
        .order_by(models.HealthExperiment.created_at.desc())
        .all()
    )
    return [_exp_to_dict(e, today) for e in exps]


@router.get("/api/health/routine-summary")
def get_routine_summary_endpoint(db: Session = Depends(get_db)):
    """Per-routine leaderboard across every dismissed experiment -- see
    get_routine_summary's own docstring."""
    return get_routine_summary(db)


@router.post("/api/health/experiments/recompute")
def recompute_experiment_outcomes(db: Session = Depends(get_db)):
    """One-off maintenance: re-run _record_outcome for every already-completed experiment,
    so analysis improvements (e.g. the habit-experiment + avg_steps confound check added
    after some experiments already ran) apply retroactively instead of only to future ones.

    Deliberately status == "dismissed", not just "!= active" -- a "skipped" experiment
    must never get an outcome recorded, including here; that's the entire point of the
    distinct status (see skip_health_experiment's docstring).

    Anchors each experiment's own 90-day lookback window to shortly after ITS OWN window,
    not today -- _rolling_obs/_load_weekly_obs are 90-day trailing windows ending at
    whatever "today" they're given, so recomputing an old experiment against
    date.today() would push its own window outside that range and silently blank it out
    instead of fixing it."""
    experiments = (
        db.query(models.HealthExperiment)
        .filter(models.HealthExperiment.status == "dismissed")
        .all()
    )
    for exp in experiments:
        anchor = date.fromisoformat(exp.started_on) + timedelta(days=exp.duration_days)
        _record_outcome(exp, db, anchor)
    db.commit()
    return {"recomputed": len(experiments)}
