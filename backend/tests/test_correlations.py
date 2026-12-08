"""
Unit tests for routers/correlations.py's _load_weekly_obs.

Focused specifically on the 90-day window: cards, food entries, and workout
entries must be excluded once they fall outside the window. This used to be
filtered in Python after loading each entire table (a real efficiency
problem as those tables grow) -- these tests confirm the SQL-level filtering
produces the same, correct result.
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from database import Base
import models
from routers.correlations import (
    _load_weekly_obs, _rolling_obs, _migrate_appsetting,
    _established_habits, _established_workouts, _established_foods,
    _nudge_if_near_duplicate, _generate_experiment, _record_outcome,
    get_or_generate_active_experiment, _strip_redundant_action_duration,
    _week_start, _current_isoweek, check_habit_for_workout, check_workout_for_habit,
    check_food_avoidance_habits, check_habit_for_food, _recent_avg_steps,
    _mentions_unsupported_calorie_target, _safe_fallback_experiment,
    _mine_absolute_metric_goal_from_text, _is_near_duplicate_habit_action,
    _routine_identity, _routine_adhered, _routine_effect, get_routine_summary,
    _compute_correlations, _compute_segments,
    _neglected_workout_category, _last_week_win, _top_past_winner,
    EXPERIMENT_CATEGORIES, _enabled_experiment_categories,
)
from routers.habits import check_habit_row


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


TODAY = date(2026, 6, 20)
RECENT_WEEK_DATE = "2026-06-13"   # within the 90-day window
OLDER_WEEK_DATE = "2026-05-30"    # within the 90-day window, ~2 weeks earlier
OUT_OF_WINDOW_DATE = "2025-10-01"  # well over 90 days before TODAY


def _add_weight(db, date_str, value):
    db.add(models.WithingsMeasurement(date=date_str, metric="weight", value=value))


def _add_card_completed_on(db, date_str):
    db.add(models.Card(
        title="Test card", section="today", position=0,
        completed=True, completed_at=datetime.fromisoformat(f"{date_str}T10:00:00"),
    ))


def _add_food_entry_on(db, date_str, quality):
    db.add(models.FoodEntry(
        raw_input="test", name="test", category="food",
        consumed_at=datetime.fromisoformat(f"{date_str}T12:00:00"), quality=quality,
    ))


def _add_sodium_on(db, date_str, sodium_mg):
    db.add(models.FoodEntry(
        raw_input="test", name="test", category="food",
        consumed_at=datetime.fromisoformat(f"{date_str}T12:00:00"), sodium_mg=sodium_mg,
    ))


def _add_hydration(db, date_str, value):
    db.add(models.WithingsMeasurement(date=date_str, metric="hydration", value=value))


def _add_workout_on(db, date_str, workout_type):
    db.add(models.WorkoutEntry(
        raw_input="test", type=workout_type,
        logged_at=datetime.fromisoformat(f"{date_str}T08:00:00"),
    ))


class TestLoadWeeklyObsDateWindow:

    def test_cards_outside_window_are_excluded(self, db):
        _add_weight(db, RECENT_WEEK_DATE, 75.0)
        _add_weight(db, OLDER_WEEK_DATE, 76.0)
        _add_card_completed_on(db, RECENT_WEEK_DATE)
        _add_card_completed_on(db, OUT_OF_WINDOW_DATE)
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)
        assert len(weight_obs) == 1
        assert weight_obs[0]["cards_done"] == 1

    def test_food_entries_outside_window_are_excluded(self, db):
        _add_weight(db, RECENT_WEEK_DATE, 75.0)
        _add_weight(db, OLDER_WEEK_DATE, 76.0)
        _add_food_entry_on(db, RECENT_WEEK_DATE, quality=8)
        _add_food_entry_on(db, OUT_OF_WINDOW_DATE, quality=1)
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)
        assert len(weight_obs) == 1
        assert weight_obs[0]["avg_food_quality"] == 8.0

    def test_workouts_outside_window_are_excluded(self, db):
        _add_weight(db, RECENT_WEEK_DATE, 75.0)
        _add_weight(db, OLDER_WEEK_DATE, 76.0)
        _add_workout_on(db, RECENT_WEEK_DATE, "run")
        _add_workout_on(db, OUT_OF_WINDOW_DATE, "run")
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)
        assert len(weight_obs) == 1
        assert weight_obs[0]["workout_days"] == 1
        assert weight_obs[0]["cardio_days"] == 1

    def test_no_entries_produces_no_observations(self, db):
        weight_obs, fat_obs, _ = _load_weekly_obs(db, TODAY)
        assert weight_obs == []
        assert fat_obs == []


class TestHydrationSodiumCorrelation:
    """hydration_obs (water weight) and avg_sodium -- added so the passive Correlation
    Scatter Plots feature can surface a sodium-vs-hydration relationship once enough data
    exists. Deliberately NOT wired into the active Health Experiments system -- see
    _load_weekly_obs's docstring."""

    # Five consecutive weekly Mondays -- wk0 only ever serves as the "previous" week for
    # wk1's delta, so it never gets its own row; wk1-wk4 give exactly 4 output rows, enough
    # to clear both _compute_correlations' (>=3) and _compute_segments' (>=4) thresholds.
    WK0, WK1, WK2, WK3, WK4 = (
        "2026-05-04", "2026-05-11", "2026-05-18", "2026-05-25", "2026-06-01",
    )

    def _seed(self, db):
        # Hydration trends up more in weeks with higher sodium intake that week.
        _add_hydration(db, self.WK0, 40.0)
        _add_hydration(db, self.WK1, 40.0)
        _add_sodium_on(db, self.WK1, 1000)
        _add_hydration(db, self.WK2, 40.5)
        _add_sodium_on(db, self.WK2, 2000)
        _add_hydration(db, self.WK3, 41.5)
        _add_sodium_on(db, self.WK3, 3500)
        _add_hydration(db, self.WK4, 40.0)
        _add_sodium_on(db, self.WK4, 800)
        db.commit()

    def test_load_weekly_obs_returns_hydration_as_a_third_series(self, db):
        self._seed(db)
        weight_obs, fat_obs, hydration_obs = _load_weekly_obs(db, TODAY)
        assert weight_obs == []
        assert fat_obs == []
        assert len(hydration_obs) == 4

    def test_avg_sodium_is_attached_to_every_outcome_series(self, db):
        _add_weight(db, self.WK0, 75.0)
        _add_weight(db, self.WK1, 75.0)
        _add_sodium_on(db, self.WK1, 1234)
        db.commit()
        weight_obs, _, _ = _load_weekly_obs(db, TODAY)
        assert weight_obs[0]["avg_sodium"] == 1234.0

    def test_compute_correlations_finds_sodium_hydration_relationship(self, db):
        self._seed(db)
        _, _, hydration_obs = _load_weekly_obs(db, TODAY)
        correlations = _compute_correlations([], [], hydration_obs)
        sodium_hydration = next(
            c for c in correlations
            if c["factor"] == "Daily sodium" and c["outcome"] == "Water weight change"
        )
        assert sodium_hydration["n"] == 4
        assert sodium_hydration["r"] > 0.5

    def test_compute_correlations_omits_hydration_outcome_by_default(self, db):
        """The active Health Experiments call site relies on this default -- passing no
        hydration_obs must never surface a "Water weight change" outcome."""
        self._seed(db)
        weight_obs, fat_obs, _ = _load_weekly_obs(db, TODAY)
        correlations = _compute_correlations(weight_obs, fat_obs)
        assert not any(c["outcome"] == "Water weight change" for c in correlations)

    def test_compute_segments_includes_hydration_when_passed(self, db):
        self._seed(db)
        _, _, hydration_obs = _load_weekly_obs(db, TODAY)
        segments = _compute_segments([], [], hydration_obs)
        assert any(
            s["factor"] == "Daily sodium" and s["outcome"] == "Water weight change"
            for s in segments
        )


class TestLoadWeeklyObsTimezone:

    def test_cards_done_bucketed_by_local_date_not_raw_utc(self, db):
        """Regression test: cards_done_by_date used to key on
        card.completed_at.strftime(...) with no offset conversion -- completed_at is a
        UTC instant. 2026-06-14T22:00:00 UTC (Sunday, same ISO week as RECENT_WEEK_DATE)
        is 2026-06-15T08:00:00 local for a client 10 hours ahead of UTC (offset=-600,
        e.g. Sydney) -- Monday, the FOLLOWING ISO week. The card must not be credited to
        RECENT_WEEK_DATE's week just because its raw UTC date happens to still fall in it."""
        _add_weight(db, RECENT_WEEK_DATE, 75.0)
        _add_weight(db, OLDER_WEEK_DATE, 76.0)
        db.add(models.Card(
            title="Test card", section="today", position=0,
            completed=True, completed_at=datetime.fromisoformat("2026-06-14T22:00:00"),
        ))
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY, tz_offset_minutes=-600)
        assert len(weight_obs) == 1
        assert weight_obs[0]["cards_done"] is None


class TestLoadWeeklyObsTripDays:
    """Trip days affect different _load_weekly_obs signals differently -- see that
    function's own docstring for the full reasoning. Weight/fat_ratio (the outcome) and
    habit completions skip trip days; steps/food/workout data (confound signals) don't."""

    def _weeks(self):
        recent_ws = _week_start(_current_isoweek(TODAY)) - timedelta(days=7)
        older_ws = recent_ws - timedelta(days=7)
        return older_ws, recent_ws

    def test_weight_on_a_trip_day_is_excluded_from_that_weeks_average(self, db):
        older_ws, recent_ws = self._weeks()
        _add_weight(db, older_ws.isoformat(), 70.0)
        _add_weight(db, recent_ws.isoformat(), 70.0)
        trip_day = recent_ws + timedelta(days=2)
        _add_weight(db, trip_day.isoformat(), 100.0)  # would badly skew the average if counted
        db.add(models.Trip(start_date=trip_day.isoformat(), end_date=trip_day.isoformat()))
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)

        assert len(weight_obs) == 1
        # If the trip-day 100.0 reading were included, delta_per_day would be nonzero.
        assert abs(weight_obs[0]["delta_per_day"]) < 1e-9

    def test_habit_completion_on_a_trip_day_is_excluded_like_a_streak_day(self, db):
        older_ws, recent_ws = self._weeks()
        _add_weight(db, older_ws.isoformat(), 70.0)
        _add_weight(db, recent_ws.isoformat(), 70.0)
        habit = models.Habit(name="Meditate")
        db.add(habit)
        db.flush()
        trip_day = recent_ws + timedelta(days=2)
        db.add(models.HabitCompletion(habit_id=habit.id, date=recent_ws.isoformat()))
        db.add(models.HabitCompletion(habit_id=habit.id, date=trip_day.isoformat()))
        db.add(models.Trip(start_date=trip_day.isoformat(), end_date=trip_day.isoformat()))
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)

        # 1 real completion out of (7 - 1 trip day) = 6 eligible days, not 2 out of 7 --
        # the trip-day completion itself doesn't count, and the denominator shrinks too.
        assert abs(weight_obs[0]["habit_rate"] - (1 / 6)) < 1e-9

    def test_steps_on_a_trip_day_are_not_excluded(self, db):
        """Steps is a confound signal (_CONFOUND_VARS), not the outcome -- a travel-driven
        step spike should stay visible so the confound check can actually catch it, not get
        silently dropped."""
        older_ws, recent_ws = self._weeks()
        _add_weight(db, older_ws.isoformat(), 70.0)
        _add_weight(db, recent_ws.isoformat(), 70.0)
        trip_day = recent_ws + timedelta(days=2)
        db.add(models.WithingsMeasurement(date=trip_day.isoformat(), metric="steps", value=20000))
        db.add(models.Trip(start_date=trip_day.isoformat(), end_date=trip_day.isoformat()))
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)

        assert weight_obs[0]["avg_steps"] == 20000

    def test_food_quality_on_a_trip_day_is_not_excluded(self, db):
        older_ws, recent_ws = self._weeks()
        _add_weight(db, older_ws.isoformat(), 70.0)
        _add_weight(db, recent_ws.isoformat(), 70.0)
        trip_day = recent_ws + timedelta(days=2)
        _add_food_entry_on(db, trip_day.isoformat(), quality=9)
        db.add(models.Trip(start_date=trip_day.isoformat(), end_date=trip_day.isoformat()))
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)

        assert weight_obs[0]["avg_food_quality"] == 9

    def test_workout_on_a_trip_day_is_not_excluded(self, db):
        older_ws, recent_ws = self._weeks()
        _add_weight(db, older_ws.isoformat(), 70.0)
        _add_weight(db, recent_ws.isoformat(), 70.0)
        trip_day = recent_ws + timedelta(days=2)
        _add_workout_on(db, trip_day.isoformat(), "row")
        db.add(models.Trip(start_date=trip_day.isoformat(), end_date=trip_day.isoformat()))
        db.commit()

        weight_obs, _, _ = _load_weekly_obs(db, TODAY)

        assert weight_obs[0]["workout_days"] == 1


class TestMigrateAppsetting:
    """_migrate_appsetting moves a legacy AppSetting-backed experiment into
    the HealthExperiment table. It's now called once at startup (main.py's
    _migrate_health_experiment) instead of on every GET /api/health/experiment
    request -- these tests cover the migration logic itself, which is
    unchanged, just relocated."""

    def test_returns_none_when_no_legacy_row(self, db):
        assert _migrate_appsetting(db) is None

    def test_migrates_legacy_row_into_table(self, db):
        # Deliberately still the OLD key names -- this simulates a JSON blob
        # written before the health_metric/health_goal rename, which
        # _migrate_appsetting must keep reading correctly regardless of what
        # the live model calls the field now.
        legacy = {
            "week": "2026-W25", "text": "Try more sleep", "hypothesis": "h",
            "action": "sleep by 10pm", "habit_id": 3,
            "withings_metric": "steps", "withings_goal": 10000,
            "created_at": "2026-06-15T08:00:00+00:00",
        }
        db.add(models.AppSetting(key="health_experiment", value=json.dumps(legacy)))
        db.commit()

        exp = _migrate_appsetting(db)

        assert exp is not None
        assert exp.started_on == "2026-06-15"  # _week_start("2026-W25")
        assert exp.text == "Try more sleep"
        assert exp.habit_id == 3
        assert exp.health_metric == "steps"

    def test_deletes_legacy_row_after_migrating(self, db):
        db.add(models.AppSetting(key="health_experiment", value=json.dumps({"week": "2026-W25"})))
        db.commit()

        _migrate_appsetting(db)

        assert db.query(models.AppSetting).filter_by(key="health_experiment").first() is None

    def test_is_a_no_op_the_second_time(self, db):
        db.add(models.AppSetting(key="health_experiment", value=json.dumps({"week": "2026-W25"})))
        db.commit()

        first = _migrate_appsetting(db)
        second = _migrate_appsetting(db)

        assert first is not None
        assert second is None
        assert db.query(models.HealthExperiment).count() == 1

    def test_malformed_legacy_row_does_not_raise(self, db):
        db.add(models.AppSetting(key="health_experiment", value="not valid json"))
        db.commit()

        assert _migrate_appsetting(db) is None


# ── Existing-routine detection ──────────────────────────────────────────────────

def _add_habit_completions(db, habit_id, today, n_days, out_of=21):
    for i in range(n_days):
        db.add(models.HabitCompletion(habit_id=habit_id, date=(today - timedelta(days=i)).isoformat()))


def _add_workout(db, workout_type, value, unit, days_ago):
    db.add(models.WorkoutEntry(
        raw_input="test", type=workout_type, value=value, unit=unit,
        logged_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
    ))


def _add_food_named(db, name, days_ago):
    db.add(models.FoodEntry(
        raw_input=name, name=name, category="food",
        consumed_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
    ))


class TestEstablishedHabits:

    def test_includes_habit_meeting_age_and_completion_thresholds(self, db):
        today = date.today()
        habit = models.Habit(name="Meditate 10 min", created_at=datetime.now(timezone.utc) - timedelta(days=30))
        db.add(habit)
        db.commit()
        _add_habit_completions(db, habit.id, today, n_days=15)  # 15/21 >= 60%
        db.commit()

        result = _established_habits(db, today)
        assert len(result) == 1
        assert result[0]["name"] == "Meditate 10 min"
        assert result[0]["completion_rate"] >= 0.6

    def test_excludes_habit_younger_than_min_age(self, db):
        today = date.today()
        habit = models.Habit(name="New habit", created_at=datetime.now(timezone.utc) - timedelta(days=5))
        db.add(habit)
        db.commit()
        _add_habit_completions(db, habit.id, today, n_days=5)
        db.commit()

        assert _established_habits(db, today) == []

    def test_excludes_habit_below_completion_threshold(self, db):
        today = date.today()
        habit = models.Habit(name="Rarely done", created_at=datetime.now(timezone.utc) - timedelta(days=30))
        db.add(habit)
        db.commit()
        db.add(models.HabitCompletion(habit_id=habit.id, date=today.isoformat()))  # 1/21
        db.commit()

        assert _established_habits(db, today) == []

    def test_excludes_archived_habits(self, db):
        today = date.today()
        habit = models.Habit(
            name="Archived", created_at=datetime.now(timezone.utc) - timedelta(days=30), archived=True,
        )
        db.add(habit)
        db.commit()
        _add_habit_completions(db, habit.id, today, n_days=21)
        db.commit()

        assert _established_habits(db, today) == []

    def test_excludes_health_metric_linked_habits(self, db):
        today = date.today()
        habit = models.Habit(
            name="Steps", created_at=datetime.now(timezone.utc) - timedelta(days=30),
            health_metric="steps", health_goal=8000,
        )
        db.add(habit)
        db.commit()
        _add_habit_completions(db, habit.id, today, n_days=21)
        db.commit()

        assert _established_habits(db, today) == []


class TestEstablishedHabitsTripDays:

    def test_a_trip_does_not_make_an_otherwise_consistent_habit_look_unestablished(self, db):
        """10 completions out of 21 raw days (~48%) would fall below the 60% threshold and
        wrongly exclude an otherwise-perfect habit -- but 7 of those 21 days were a trip, so
        the real eligible window is 14 days, and 10/14 (~71%) correctly clears the bar."""
        today = date(2026, 6, 20)
        habit = models.Habit(name="Meditate 10 min", created_at=datetime(2026, 5, 1))
        db.add(habit)
        db.flush()
        trip_start = today - timedelta(days=10)
        trip_end = today - timedelta(days=4)  # days_ago 4..10, 7 days
        db.add(models.Trip(start_date=trip_start.isoformat(), end_date=trip_end.isoformat()))
        # 10 completions on non-trip days within the 21-day window (days_ago 0-2, 11-17).
        for days_ago in list(range(0, 3)) + list(range(11, 18)):
            db.add(models.HabitCompletion(habit_id=habit.id, date=(today - timedelta(days=days_ago)).isoformat()))
        db.commit()

        result = _established_habits(db, today)

        assert len(result) == 1
        assert abs(result[0]["completion_rate"] - (10 / 14)) < 0.01


class TestEstablishedHabitsTimezone:

    def test_habit_age_uses_local_created_date_not_raw_utc(self, db):
        """Regression test: `created = h.created_at.date()` used to read the SERVER's
        UTC date directly, with no offset conversion. 2026-08-05T15:00:00 UTC is
        2026-08-06 01:00 local for a client 10 hours ahead of UTC (offset=-600, e.g.
        Sydney) -- one day YOUNGER than the raw UTC date suggests, which is exactly
        enough to flip whether a 14-day-min-age habit created on Aug 5 (UTC) already
        qualifies as established when local "today" is Aug 19."""
        today = date(2026, 8, 19)
        habit = models.Habit(name="Borderline habit", created_at=datetime(2026, 8, 5, 15, 0))
        db.add(habit)
        db.commit()
        _add_habit_completions(db, habit.id, today, n_days=15)
        db.commit()

        assert _established_habits(db, today, tz_offset_minutes=-600) == []


class TestEstablishedWorkouts:

    def test_includes_type_meeting_session_threshold(self, db):
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
        db.commit()

        result = _established_workouts(db, date.today())
        assert len(result) == 1
        assert result[0]["type"] == "row"
        assert result[0]["avg_value"] == 1.5
        assert result[0]["unit"] == "mi"

    def test_excludes_type_below_session_threshold(self, db):
        for i in range(2):
            _add_workout(db, "swim", 500, "m", days_ago=i * 7)
        db.commit()

        assert _established_workouts(db, date.today()) == []

    def test_excludes_entries_outside_window(self, db):
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=100)
        db.commit()

        assert _established_workouts(db, date.today()) == []

    def test_picks_most_common_unit(self, db):
        _add_workout(db, "row", 1.0, "mi", days_ago=0)
        _add_workout(db, "row", 1.5, "mi", days_ago=7)
        _add_workout(db, "row", 2000, "m", days_ago=14)
        db.commit()

        result = _established_workouts(db, date.today())
        assert result[0]["unit"] == "mi"

    def test_a_trip_does_not_understate_sessions_per_week(self, db):
        """5 sessions over the full 42-day window would be ~0.83/week, but 7 of those days
        were a trip -- the real eligible window is 35 days (5 weeks), so 5 sessions is
        really a clean 1x/week, not diluted by days there was no reasonable chance to log one."""
        today = date.today()
        trip_start = today - timedelta(days=16)
        trip_end = today - timedelta(days=10)  # 7-day trip, days_ago 10-16
        db.add(models.Trip(start_date=trip_start.isoformat(), end_date=trip_end.isoformat()))
        for days_ago in [0, 7, 21, 28, 35]:
            _add_workout(db, "row", 1.5, "mi", days_ago=days_ago)
        db.commit()

        result = _established_workouts(db, today)

        assert len(result) == 1
        assert result[0]["sessions_per_week"] == 1.0


class TestEstablishedFoods:

    def test_includes_food_meeting_day_threshold(self, db):
        for i in range(4):
            _add_food_named(db, "coffee", days_ago=i * 5)  # 4 distinct days within 21
        db.commit()

        result = _established_foods(db, date.today())
        assert len(result) == 1
        assert result[0]["name"] == "coffee"
        assert result[0]["days_per_week"] > 0

    def test_excludes_food_below_day_threshold(self, db):
        for i in range(2):
            _add_food_named(db, "pizza", days_ago=i * 5)
        db.commit()

        assert _established_foods(db, date.today()) == []

    def test_counts_distinct_days_not_raw_entries(self, db):
        # 5 entries all on the SAME day -- 1 distinct day, below the 4-day
        # threshold even though the raw entry count (5) would clear it.
        for _ in range(5):
            _add_food_named(db, "coffee", days_ago=0)
        db.commit()

        assert _established_foods(db, date.today()) == []

    def test_excludes_entries_outside_window(self, db):
        for i in range(4):
            _add_food_named(db, "coffee", days_ago=30 + i)
        db.commit()

        assert _established_foods(db, date.today()) == []

    def test_matches_case_insensitively(self, db):
        _add_food_named(db, "Coffee", days_ago=0)
        _add_food_named(db, "coffee", days_ago=5)
        _add_food_named(db, "COFFEE", days_ago=10)
        _add_food_named(db, "cOffee", days_ago=15)
        db.commit()

        result = _established_foods(db, date.today())
        assert len(result) == 1
        assert result[0]["name"] == "coffee"

    def test_sorted_by_frequency_descending_and_capped_at_8(self, db):
        for n in range(10):
            name = f"food{n}"
            # food0 gets 11 occurrences (most frequent), food9 gets 4 (least, still established)
            for i in range(4 + (10 - n)):
                _add_food_named(db, name, days_ago=i)
        db.commit()

        result = _established_foods(db, date.today())
        assert len(result) == 8
        assert result[0]["name"] == "food0"
        assert all(result[i]["days_per_week"] >= result[i + 1]["days_per_week"] for i in range(len(result) - 1))

    def test_a_trip_does_not_understate_days_per_week(self, db):
        today = date.today()
        trip_start = today - timedelta(days=16)
        trip_end = today - timedelta(days=10)  # 7-day trip, days_ago 10-16
        db.add(models.Trip(start_date=trip_start.isoformat(), end_date=trip_end.isoformat()))
        for days_ago in [0, 5, 19, 20]:
            _add_food_named(db, "coffee", days_ago=days_ago)
        db.commit()

        result = _established_foods(db, today)

        assert len(result) == 1
        # eligible_weeks = (21 - 7) / 7 = 2; 4 distinct days / 2 weeks = 2.0/week
        assert result[0]["days_per_week"] == 2.0


class TestNudgeIfNearDuplicate:

    def test_returns_unchanged_when_no_prior_experiment(self):
        goal, workout_target = _nudge_if_near_duplicate("steps", 8000, None, None, None)
        assert (goal, workout_target) == (8000, None)

    def test_nudges_identical_health_goal(self):
        prev = models.HealthExperiment(started_on="2020-01-01", text="t", health_metric="steps", health_goal=8000.0)
        goal, _ = _nudge_if_near_duplicate("steps", 8000, None, None, prev)
        assert goal == 9600

    def test_leaves_meaningfully_different_health_goal_unchanged(self):
        prev = models.HealthExperiment(started_on="2020-01-01", text="t", health_metric="steps", health_goal=8000.0)
        goal, _ = _nudge_if_near_duplicate("steps", 10000, None, None, prev)
        assert goal == 10000

    def test_leaves_different_metric_unchanged(self):
        prev = models.HealthExperiment(started_on="2020-01-01", text="t", health_metric="weight", health_goal=75.0)
        goal, _ = _nudge_if_near_duplicate("steps", 8000, None, None, prev)
        assert goal == 8000

    def test_nudges_identical_workout_target(self):
        prev = models.HealthExperiment(started_on="2020-01-01", text="t", workout_type="row", workout_target_value=2.0)
        _, target = _nudge_if_near_duplicate(None, None, "row", 2.0, prev)
        assert target == 2.4

    def test_leaves_different_workout_type_unchanged(self):
        prev = models.HealthExperiment(started_on="2020-01-01", text="t", workout_type="run", workout_target_value=3.0)
        _, target = _nudge_if_near_duplicate(None, None, "row", 2.0, prev)
        assert target == 2.0


class TestRecordOutcomeWorkout:

    def test_computes_baseline_and_experiment_averages_and_pvalue(self, db):
        started = date(2026, 3, 9)
        for i, v in enumerate([1.0, 1.1, 0.9, 1.0]):
            db.add(models.WorkoutEntry(
                raw_input="row", type="row", value=v, unit="mi",
                logged_at=datetime.combine(started - timedelta(days=14 + i), datetime.min.time()),
            ))
        for i, v in enumerate([2.0, 1.9, 2.1, 2.0]):
            db.add(models.WorkoutEntry(
                raw_input="row", type="row", value=v, unit="mi",
                logged_at=datetime.combine(started + timedelta(days=i), datetime.min.time()),
            ))
        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", workout_type="row",
            workout_target_value=2.0, workout_unit="mi",
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.workout_baseline_n == 4
        assert exp.workout_experiment_n == 4
        assert abs(exp.workout_baseline_avg - 1.0) < 0.05
        assert abs(exp.workout_experiment_avg - 2.0) < 0.05
        assert exp.workout_p is not None
        assert exp.workout_p < 0.05

    def test_leaves_workout_fields_none_when_no_workout_type(self, db):
        exp = models.HealthExperiment(started_on="2026-03-09", text="t")
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.workout_baseline_avg is None
        assert exp.workout_p is None

    def test_p_stays_none_with_insufficient_samples(self, db):
        started = date(2026, 3, 16)
        db.add(models.WorkoutEntry(
            raw_input="row", type="row", value=2.0, unit="mi",
            logged_at=datetime.combine(started, datetime.min.time()),
        ))
        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", workout_type="row",
            workout_target_value=2.0, workout_unit="mi",
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.workout_experiment_n == 1
        assert exp.workout_p is None

    def test_baseline_uses_only_weeks_workout_was_actually_present(self, db):
        # Same setup shape as TestRecordOutcomeFood's equivalent test -- 5
        # consecutive weekly weight readings, workout logged only in the
        # windows behind readings[1] and readings[3]. Anchoring the
        # experiment's own started_on to the LAST reading (base+28) makes
        # _rolling_obs tile the timeline in exactly the same 5 one-reading
        # windows a real calendar week grouping would have produced here,
        # since the readings are already 7 days apart.
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)
        weight_rows, _ = _rolling_obs(db, base + timedelta(days=35), started, 7)
        assert len(weight_rows) == 4

        for offset in (7, 21):
            db.add(models.WorkoutEntry(
                raw_input="row", type="row", value=1.5, unit="mi",
                logged_at=datetime.combine(base + timedelta(days=offset), datetime.min.time()),
            ))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", workout_type="row",
            workout_target_value=2.0, workout_unit="mi",
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        assert exp.workout_baseline_weeks_n == 2
        by_window = {r["window_start"]: r["delta_per_day"] for r in weight_rows}
        expected = (by_window[(base + timedelta(days=7)).isoformat()]
                    + by_window[(base + timedelta(days=21)).isoformat()]) / 2
        assert abs(exp.weight_baseline - expected) < 1e-6

    def test_falls_back_to_generic_baseline_with_fewer_than_2_present_weeks(self, db):
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)
        weight_rows, _ = _rolling_obs(db, base + timedelta(days=35), started, 7)

        db.add(models.WorkoutEntry(
            raw_input="row", type="row", value=1.5, unit="mi",
            logged_at=datetime.combine(base + timedelta(days=7), datetime.min.time()),
        ))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", workout_type="row",
            workout_target_value=2.0, workout_unit="mi",
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        assert exp.workout_baseline_weeks_n is None
        generic = sum(r["delta_per_day"] for r in weight_rows if r["window_start"] != started.isoformat()) / 3
        assert abs(exp.weight_baseline - generic) < 1e-6

    def test_confound_check_compares_average_calories(self, db):
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)

        for offset, cals in ((7, 2000), (21, 2200)):
            d = base + timedelta(days=offset)
            db.add(models.WorkoutEntry(raw_input="row", type="row", value=1.5, unit="mi",
                                        logged_at=datetime.combine(d, datetime.min.time())))
            db.add(models.FoodEntry(raw_input="lunch", name="Lunch", category="food", calories=cals,
                                     consumed_at=datetime.combine(d, datetime.min.time())))
        db.add(models.FoodEntry(raw_input="lunch", name="Lunch", category="food", calories=1500,
                                 consumed_at=datetime.combine(started, datetime.min.time())))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", workout_type="row",
            workout_target_value=2.0, workout_unit="mi",
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        confounds = json.loads(exp.confounds)
        assert confounds["avg_calories"] == {"baseline": 2100.0, "experiment": 1500.0}

    def test_confound_check_also_compares_average_steps(self, db):
        """Steps was tracked all along but never checked as a confound for any experiment
        type -- only calories was. Same matched-baseline windows as the calorie test above,
        just a different rival variable."""
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)

        for offset, steps in ((7, 6000), (21, 6400)):
            d = base + timedelta(days=offset)
            db.add(models.WorkoutEntry(raw_input="row", type="row", value=1.5, unit="mi",
                                        logged_at=datetime.combine(d, datetime.min.time())))
            db.add(models.WithingsMeasurement(date=d.isoformat(), metric="steps", value=steps))
        db.add(models.WithingsMeasurement(date=started.isoformat(), metric="steps", value=18000))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", workout_type="row",
            workout_target_value=2.0, workout_unit="mi",
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        confounds = json.loads(exp.confounds)
        assert confounds["avg_steps"] == {"baseline": 6200.0, "experiment": 18000.0}

    def test_weight_delta_is_computed_for_a_window_not_aligned_to_a_calendar_week(self, db):
        """The whole point of the rolling-window rework: an experiment's own window is
        never clipped to an ISO calendar week. base here is a Wednesday, not a Monday --
        confirms _rolling_obs still finds a real weight_delta/baseline for it rather than
        silently coming up empty because the window doesn't start on a "real" week
        boundary."""
        base = date(2026, 3, 4)
        assert base.isoweekday() == 3  # Wednesday, deliberately not a Monday
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)
        exp = models.HealthExperiment(started_on=started.isoformat(), text="t")
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        assert exp.weight_delta is not None
        assert exp.weight_baseline is not None


class TestRecordOutcomeHabit:
    """Habit-backed experiments (e.g. "sleep 8 hours") previously got no confound check at
    all -- no matched baseline (impossible anyway: the tracking habit is always freshly
    created for that one week, with no prior history of its own to match against) AND no
    confound check against the generic all-other-weeks baseline either. Now they get the
    same confound check food/workout experiments do, just against that generic baseline."""

    def test_confound_check_runs_against_the_generic_baseline(self, db):
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            d = base + timedelta(days=7 * i)
            _add_weight(db, d.isoformat(), w)
            db.add(models.WithingsMeasurement(
                date=d.isoformat(), metric="steps", value=6000.0 if i < 4 else 18000.0,
            ))
        db.commit()

        started = base + timedelta(days=28)
        exp = models.HealthExperiment(started_on=started.isoformat(), text="t")
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        confounds = json.loads(exp.confounds)
        assert confounds["avg_steps"] == {"baseline": 6000.0, "experiment": 18000.0}

    def test_confounds_is_none_when_theres_no_data_to_compare(self, db):
        exp = models.HealthExperiment(started_on="2026-03-23", text="t")
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.confounds is None


class TestRecordOutcomeHabitCompletionRateTripDays:

    def test_trip_days_are_excluded_from_both_sides_of_the_rate(self, db):
        started = date(2026, 3, 9)
        habit = models.Habit(name="Meditate")
        db.add(habit)
        db.flush()
        exp = models.HealthExperiment(started_on=started.isoformat(), text="t", habit_id=habit.id)
        db.add(exp)
        trip_start = started + timedelta(days=3)
        trip_end = started + timedelta(days=4)
        db.add(models.Trip(start_date=trip_start.isoformat(), end_date=trip_end.isoformat()))
        # Completed on days 0, 1, 2 (non-trip) -- 3 out of (7 - 2) = 5 eligible days.
        for i in [0, 1, 2]:
            db.add(models.HabitCompletion(habit_id=habit.id, date=(started + timedelta(days=i)).isoformat()))
        db.commit()

        _record_outcome(exp, db, started + timedelta(days=10))

        assert abs(exp.habit_completion_rate - (3 / 5)) < 1e-9

    def test_a_completion_during_a_trip_does_not_push_the_rate_above_one(self, db):
        started = date(2026, 3, 9)
        habit = models.Habit(name="Meditate")
        db.add(habit)
        db.flush()
        exp = models.HealthExperiment(started_on=started.isoformat(), text="t", habit_id=habit.id)
        db.add(exp)
        trip_day = started + timedelta(days=3)
        db.add(models.Trip(start_date=trip_day.isoformat(), end_date=trip_day.isoformat()))
        for i in range(7):
            db.add(models.HabitCompletion(habit_id=habit.id, date=(started + timedelta(days=i)).isoformat()))
        db.commit()

        _record_outcome(exp, db, started + timedelta(days=10))

        assert exp.habit_completion_rate == 1.0

    def test_habit_completion_rate_is_prorated_to_elapsed_days_not_a_fixed_seven(self, db):
        """The exact bug this whole rolling-window rework fixes: a mid-window dismiss
        (or skip) used to still divide by a hardcoded 7, unfairly penalizing a window
        that never got the full 7 days to prove itself. An experiment started 3 days ago
        and recorded today must have a denominator of 3, not 7."""
        started = date.today() - timedelta(days=3)
        habit = models.Habit(name="Meditate")
        db.add(habit)
        db.flush()
        exp = models.HealthExperiment(started_on=started.isoformat(), text="t", habit_id=habit.id)
        db.add(exp)
        # Completed on 2 of the 3 days that have actually elapsed.
        db.add(models.HabitCompletion(habit_id=habit.id, date=started.isoformat()))
        db.add(models.HabitCompletion(habit_id=habit.id, date=(started + timedelta(days=1)).isoformat()))
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.habit_completion_rate == round(2 / 3, 3)


class TestRoutineIdentity:

    def test_metric_identity(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", health_metric="steps")
        assert _routine_identity(exp) == ("metric", "steps")

    def test_workout_identity(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", workout_type="row")
        assert _routine_identity(exp) == ("workout", "row")

    def test_food_identity(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", food_name="coffee")
        assert _routine_identity(exp) == ("food", "coffee")

    def test_habit_routine_has_no_identity(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", action="screen-free time", routine_type="habit",
        )
        assert _routine_identity(exp) is None

    def test_no_fields_set_has_no_identity(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t")
        assert _routine_identity(exp) is None


class TestRoutineAdhered:

    def test_food_adhered_when_cut_to_half_or_less(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", food_name="coffee",
            food_baseline_frequency=4.0, food_experiment_count=1,
        )
        assert _routine_adhered(exp) is True

    def test_food_not_adhered_when_still_at_usual_frequency(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", food_name="coffee",
            food_baseline_frequency=4.0, food_experiment_count=4,
        )
        assert _routine_adhered(exp) is False

    def test_food_unknown_when_missing_data(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", food_name="coffee")
        assert _routine_adhered(exp) is None

    def test_workout_adhered_via_significant_pvalue(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=1.05, workout_p=0.01,
        )
        assert _routine_adhered(exp) is True

    def test_workout_adhered_via_target_met(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.5,
        )
        assert _routine_adhered(exp) is True

    def test_workout_not_adhered_when_neither_condition_met(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=1.1,
            workout_target_value=2.0, workout_p=0.5,
        )
        assert _routine_adhered(exp) is False

    def test_workout_unknown_when_missing_data(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", workout_type="row")
        assert _routine_adhered(exp) is None

    def test_metric_adhered_via_habit_completion_rate(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", health_metric="steps", habit_completion_rate=0.7,
        )
        assert _routine_adhered(exp) is True

    def test_metric_not_adhered_below_half(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", health_metric="steps", habit_completion_rate=0.3,
        )
        assert _routine_adhered(exp) is False

    def test_metric_unknown_when_no_habit(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", health_metric="steps")
        assert _routine_adhered(exp) is None


class TestRoutineEffect:

    def test_averages_weight_and_fat_when_both_present(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t",
            weight_delta=-0.05, weight_baseline=-0.01,
            fat_delta=-0.03, fat_baseline=-0.01,
        )
        assert abs(_routine_effect(exp) - ((-0.04 + -0.02) / 2)) < 1e-9

    def test_uses_weight_only_when_no_fat_data(self):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert abs(_routine_effect(exp) - -0.04) < 1e-9

    def test_none_when_neither_present(self):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t")
        assert _routine_effect(exp) is None


class TestGetRoutineSummary:

    def _dismissed(self, db, **kwargs):
        defaults = dict(started_on="2026-03-02", text="t", status="dismissed")
        defaults.update(kwargs)
        exp = models.HealthExperiment(**defaults)
        db.add(exp)
        db.commit()
        return exp

    def test_groups_repeated_attempts_at_the_same_routine(self, db):
        self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        self._dismissed(
            db, started_on="2026-04-06", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.06, weight_baseline=-0.01,
        )
        results = get_routine_summary(db)
        assert len(results) == 1
        assert results[0]["category"] == "workout"
        assert results[0]["label"] == "row"
        assert results[0]["n"] == 2
        assert results[0]["verdict"] == "positive"
        assert results[0]["better_weeks"] == 2

    def test_excludes_non_adhered_experiments(self, db):
        self._dismissed(
            db, food_name="coffee", food_baseline_frequency=4.0, food_experiment_count=4,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert get_routine_summary(db) == []

    def test_excludes_active_experiments(self, db):
        self._dismissed(
            db, status="active", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert get_routine_summary(db) == []

    def test_excludes_habit_routine_experiments(self, db):
        self._dismissed(
            db, action="screen-free time", routine_type="habit",
            habit_completion_rate=1.0,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert get_routine_summary(db) == []

    def test_negative_verdict_when_effect_is_worse(self, db):
        self._dismissed(
            db, food_name="coffee", food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=0.05, weight_baseline=-0.01,
        )
        results = get_routine_summary(db)
        assert results[0]["verdict"] == "negative"
        assert results[0]["worse_weeks"] == 1

    def test_mixed_verdict_when_effects_disagree(self, db):
        self._dismissed(
            db, food_name="coffee", food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        self._dismissed(
            db, started_on="2026-04-06", food_name="coffee",
            food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=0.05, weight_baseline=-0.01,
        )
        results = get_routine_summary(db)
        assert results[0]["verdict"] == "mixed"
        assert results[0]["n"] == 2

    def test_inconclusive_when_no_clear_effect(self, db):
        self._dismissed(
            db, food_name="coffee", food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=0.0, weight_baseline=0.0,
        )
        results = get_routine_summary(db)
        assert results[0]["verdict"] == "inconclusive"

    def test_positive_routines_sort_before_negative(self, db):
        self._dismissed(
            db, food_name="coffee", food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=0.05, weight_baseline=-0.01,
        )
        self._dismissed(
            db, started_on="2026-04-06", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        results = get_routine_summary(db)
        assert [r["verdict"] for r in results] == ["positive", "negative"]


class TestNeglectedWorkoutCategory:

    def test_missing_strength_when_only_cardio_established(self):
        established = [{"type": "row", "sessions_per_week": 3, "avg_value": 1.5, "unit": "mi"}]
        assert _neglected_workout_category(established) == "strength"

    def test_missing_cardio_when_only_strength_established(self):
        established = [{"type": "strength", "sessions_per_week": 2, "avg_value": 1, "unit": None}]
        assert _neglected_workout_category(established) == "cardio"

    def test_none_when_both_established(self):
        established = [
            {"type": "row", "sessions_per_week": 3, "avg_value": 1.5, "unit": "mi"},
            {"type": "strength", "sessions_per_week": 2, "avg_value": 1, "unit": None},
        ]
        assert _neglected_workout_category(established) is None

    def test_none_when_neither_established(self):
        established = [{"type": "yoga", "sessions_per_week": 2, "avg_value": 1, "unit": None}]
        assert _neglected_workout_category(established) is None

    def test_none_when_nothing_established(self):
        assert _neglected_workout_category([]) is None


class TestLastWeekWin:

    def _dismissed(self, db, **kwargs):
        defaults = dict(started_on="2026-03-02", text="t", status="dismissed")
        defaults.update(kwargs)
        exp = models.HealthExperiment(**defaults)
        db.add(exp)
        db.commit()
        return exp

    def test_returns_the_experiment_when_adhered_and_better_than_baseline(self, db):
        exp = self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert _last_week_win(db).id == exp.id

    def test_none_when_the_most_recent_experiment_is_still_active(self, db):
        self._dismissed(
            db, status="active", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert _last_week_win(db) is None

    def test_none_when_not_adhered(self, db):
        self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=1.0,
            workout_target_value=2.0, workout_p=0.9,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert _last_week_win(db) is None

    def test_none_when_effect_is_not_better(self, db):
        self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=0.05, weight_baseline=-0.01,
        )
        assert _last_week_win(db) is None

    def test_none_when_no_stable_identity(self, db):
        self._dismissed(
            db, routine_type="habit", action="screen-free time", habit_completion_rate=1.0,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        assert _last_week_win(db) is None

    def test_none_when_no_experiments_exist(self, db):
        assert _last_week_win(db) is None


class TestTopPastWinner:

    def _dismissed(self, db, **kwargs):
        defaults = dict(started_on="2026-03-02", text="t", status="dismissed")
        defaults.update(kwargs)
        exp = models.HealthExperiment(**defaults)
        db.add(exp)
        db.commit()
        return exp

    def test_returns_the_top_positive_routine(self, db):
        self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        # exclude_recent=0 isolates "finds the top positive routine" from the separate
        # recency-exclusion behavior covered by the tests below.
        result = _top_past_winner(db, exclude_recent=0)
        assert result["category"] == "workout"
        assert result["label"] == "row"

    def test_none_when_nothing_positive(self, db):
        self._dismissed(
            db, food_name="coffee", food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=0.05, weight_baseline=-0.01,
        )
        assert _top_past_winner(db) is None

    def test_excludes_a_winner_tried_again_recently(self, db):
        self._dismissed(
            db, started_on="2026-01-26", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        # Tried again more recently (any status/outcome) -- shouldn't be resurfaced as
        # "not tried again recently" when it literally was.
        self._dismissed(db, started_on="2026-02-23", workout_type="row", action="Row 2.2 mi")

        assert _top_past_winner(db, exclude_recent=4) is None

    def test_includes_a_winner_not_tried_in_a_while(self, db):
        self._dismissed(
            db, started_on="2025-12-29", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        # 3 unrelated experiments created after the win. _recent_experiments orders by
        # created_at, so with exclude_recent=4 all 4 rows (including the row win itself)
        # count as "recent"; with exclude_recent=3 only the 3 newest do, leaving the row
        # win outside the window and eligible again.
        for i in range(3):
            self._dismissed(db, started_on=f"2026-04-{10 + i:02d}", health_metric="steps", health_goal=8000)

        assert _top_past_winner(db, exclude_recent=4) is None
        assert _top_past_winner(db, exclude_recent=3)["label"] == "row"

    def test_skips_a_winner_in_a_disabled_category_to_the_next_best(self, db):
        self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.08, weight_baseline=-0.01,  # stronger effect than the food one
        )
        self._dismissed(
            db, started_on="2026-03-09", food_name="coffee",
            food_baseline_frequency=4.0, food_experiment_count=0,
            weight_delta=-0.03, weight_baseline=-0.01,
        )

        result = _top_past_winner(db, exclude_recent=0, enabled_categories={"diet", "habits"})
        assert result["category"] == "food"
        assert result["label"] == "coffee"


class TestEnabledExperimentCategories:

    def _set_disabled(self, db, categories):
        db.add(models.AppSetting(
            key="health_experiment_disabled_categories", value=json.dumps(categories),
        ))
        db.commit()

    def test_all_enabled_by_default(self, db):
        assert _enabled_experiment_categories(db) == set(EXPERIMENT_CATEGORIES)

    def test_respects_a_disabled_category(self, db):
        self._set_disabled(db, ["diet"])
        assert _enabled_experiment_categories(db) == set(EXPERIMENT_CATEGORIES) - {"diet"}

    def test_a_category_absent_from_the_stored_list_is_enabled(self, db):
        # Simulates a disabled-list saved before some category existed -- opt-OUT means
        # anything missing (including something new) is enabled, not silently excluded.
        self._set_disabled(db, ["diet"])
        assert "habits" in _enabled_experiment_categories(db)


class TestRecomputeExperimentOutcomes:
    """POST /api/health/experiments/recompute -- re-runs _record_outcome for every
    already-completed experiment, so the habit/steps confound check (and any future analysis
    improvement) applies retroactively instead of only to experiments that haven't run yet."""

    def test_recomputes_every_non_active_experiment_and_returns_the_count(self, db):
        db.add(models.HealthExperiment(started_on="2026-01-26", text="t", status="dismissed"))
        db.add(models.HealthExperiment(started_on="2026-02-02", text="t", status="dismissed"))
        db.add(models.HealthExperiment(started_on="2026-02-09", text="t", status="active"))
        db.commit()

        from routers.correlations import recompute_experiment_outcomes
        result = recompute_experiment_outcomes(db=db)

        assert result == {"recomputed": 2}

    def test_anchors_to_the_experiments_own_window_not_today(self, db):
        """The bug this guards against: recomputing an old experiment against
        date.today() would push its own window outside _rolling_obs's 90-day trailing
        lookback and silently blank weight_delta/confounds instead of fixing them."""
        old_base = date(2026, 1, 5)  # far enough back that date.today() in these tests
                                       # (anchored around 2026-06-20 elsewhere in this file)
                                       # would put it well outside a 90-day trailing window
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            d = old_base + timedelta(days=7 * i)
            _add_weight(db, d.isoformat(), w)
            db.add(models.WithingsMeasurement(
                date=d.isoformat(), metric="steps", value=6000.0 if i < 4 else 18000.0,
            ))
        db.commit()

        started = old_base + timedelta(days=28)
        exp = models.HealthExperiment(started_on=started.isoformat(), text="t", status="dismissed")
        db.add(exp)
        db.commit()

        from routers.correlations import recompute_experiment_outcomes
        recompute_experiment_outcomes(db=db)
        db.refresh(exp)

        assert exp.weight_delta is not None
        assert exp.confounds is not None
        confounds = json.loads(exp.confounds)
        assert confounds["avg_steps"] == {"baseline": 6000.0, "experiment": 18000.0}

    def test_active_experiments_are_left_untouched(self, db):
        exp = models.HealthExperiment(started_on="2026-02-09", text="t", status="active")
        db.add(exp)
        db.commit()

        from routers.correlations import recompute_experiment_outcomes
        recompute_experiment_outcomes(db=db)
        db.refresh(exp)

        assert exp.weight_delta is None
        assert exp.status == "active"

    def test_skipped_experiments_are_left_untouched(self, db):
        """A skipped experiment must never get an outcome recorded, including by this
        maintenance endpoint -- that's the entire point of the distinct status. Its
        filter must be status == "dismissed" specifically, not just "!= active"."""
        exp = models.HealthExperiment(started_on="2026-02-09", text="t", status="skipped")
        db.add(exp)
        db.commit()

        from routers.correlations import recompute_experiment_outcomes
        result = recompute_experiment_outcomes(db=db)
        db.refresh(exp)

        assert result == {"recomputed": 0}
        assert exp.weight_delta is None
        assert exp.status == "skipped"


class TestSkipHealthExperiment:
    """POST /api/health/experiment/skip -- ends the active experiment WITHOUT recording
    an outcome, for when the user never engaged with it at all. `request` is accepted by
    the route signature (for consistency with every other local-date-sensitive endpoint
    in this router) but never actually used in the body, so these tests call it directly
    with request=None rather than constructing a real Request."""

    def _skip(self, db):
        from routers.correlations import skip_health_experiment
        return skip_health_experiment(request=None, db=db)

    def test_skipping_sets_status_and_never_calls_record_outcome(self, db):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t")
        db.add(exp)
        db.commit()

        result = self._skip(db)
        db.refresh(exp)

        assert result == {"ok": True}
        assert exp.status == "skipped"
        assert exp.dismissed_at is not None
        assert exp.weight_delta is None
        assert exp.habit_completion_rate is None
        assert exp.confounds is None

    def test_skipping_archives_the_linked_habit(self, db):
        habit = models.Habit(name="🧪 Walk 8,000 steps")
        db.add(habit)
        db.flush()
        exp = models.HealthExperiment(started_on="2026-03-02", text="t", habit_id=habit.id)
        db.add(exp)
        db.commit()

        self._skip(db)
        db.refresh(habit)

        assert habit.archived is True
        assert habit.archived_at is not None

    def test_noop_when_nothing_is_active(self, db):
        result = self._skip(db)
        assert result == {"ok": True}

    def test_skipped_experiment_is_invisible_to_the_routine_summary(self, db):
        habit = models.Habit(name="🧪 Row 2 miles")
        db.add(habit)
        db.flush()
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01, habit_id=habit.id,
        )
        db.add(exp)
        db.commit()

        self._skip(db)

        assert get_routine_summary(db) == []

    def test_skipped_experiment_is_not_a_last_week_win_candidate(self, db):
        exp = models.HealthExperiment(
            started_on="2026-03-02", text="t", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
        )
        db.add(exp)
        db.commit()

        self._skip(db)

        assert _last_week_win(db) is None

    def test_next_get_generates_a_fresh_experiment_after_skip(self, db):
        """The active-experiment guards were simplified to "is any row active" (see §3 of
        the rolling-window plan) specifically so a Skip doesn't need its own generation
        logic -- the very next GET already generates one once none is active. No
        correlation data is seeded here, so the real generation path falls through to
        the canned "not enough data" experiment -- that's fine, this test only cares that
        a genuinely NEW row gets created, not what it says."""
        exp = models.HealthExperiment(started_on="2026-03-02", text="t")
        db.add(exp)
        db.commit()
        skipped_id = exp.id

        self._skip(db)

        from routers.correlations import get_health_experiment
        fake_request = MagicMock()
        fake_request.headers.get.return_value = ""  # falls back to date.today()/UTC offset 0
        response = get_health_experiment(request=fake_request, db=db)

        assert response["status"] == "active"
        assert response["id"] != skipped_id


class TestRecordOutcomeFood:

    def test_counts_matching_entries_during_experiment_week(self, db):
        started = date(2026, 3, 16)
        for i in range(3):
            db.add(models.FoodEntry(
                raw_input="coffee", name="Coffee", category="food",
                consumed_at=datetime.combine(started + timedelta(days=i), datetime.min.time()),
            ))
        # A different food, and a matching food outside the experiment window -- neither should count
        db.add(models.FoodEntry(
            raw_input="tea", name="Tea", category="drink",
            consumed_at=datetime.combine(started + timedelta(days=1), datetime.min.time()),
        ))
        db.add(models.FoodEntry(
            raw_input="coffee", name="Coffee", category="food",
            consumed_at=datetime.combine(started - timedelta(days=3), datetime.min.time()),
        ))
        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0,
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.food_experiment_count == 3

    def test_zero_when_food_not_logged_that_week(self, db):
        exp = models.HealthExperiment(
            started_on="2026-03-23", text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0,
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.food_experiment_count == 0

    def test_leaves_food_experiment_count_none_when_no_food_name(self, db):
        exp = models.HealthExperiment(started_on="2026-03-02", text="t")
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.food_experiment_count is None

    def test_baseline_uses_only_weeks_food_was_actually_present(self, db):
        # 5 consecutive weekly weight readings -> 4 window-over-window delta rows.
        # Food logged in the windows behind readings[1] and readings[3] only --
        # not the window behind readings[2], and not the experiment window itself.
        # Anchoring started_on to the LAST reading (base+28) makes _rolling_obs tile
        # the timeline in exactly the same 5 one-reading windows a real calendar week
        # grouping would have, since the readings are already 7 days apart.
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)
        weight_rows, _ = _rolling_obs(db, base + timedelta(days=35), started, 7)
        assert len(weight_rows) == 4

        for offset in (7, 21):  # windows behind readings[1] and readings[3]
            d = base + timedelta(days=offset)
            db.add(models.FoodEntry(raw_input="coffee", name="Coffee", category="food",
                                     consumed_at=datetime.combine(d, datetime.min.time())))
            db.add(models.FoodEntry(raw_input="coffee", name="Coffee", category="food",
                                     consumed_at=datetime.combine(d + timedelta(days=1), datetime.min.time())))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0,
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        assert exp.food_baseline_weeks_n == 2
        by_window = {r["window_start"]: r["delta_per_day"] for r in weight_rows}
        expected = (by_window[(base + timedelta(days=7)).isoformat()]
                    + by_window[(base + timedelta(days=21)).isoformat()]) / 2
        assert abs(exp.weight_baseline - expected) < 1e-6
        # The all-other-windows generic average (windows at day7,14,21) would differ
        # from the food-matched one (day7,21 only) -- confirms the override actually
        # changed the value rather than coincidentally matching.
        generic = sum(r["delta_per_day"] for r in weight_rows if r["window_start"] != started.isoformat()) / 3
        assert abs(exp.weight_baseline - generic) > 1e-6

    def test_confound_check_compares_average_calories(self, db):
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)

        for offset, cals in ((7, 2000), (21, 2200)):  # the two food-present windows
            d = base + timedelta(days=offset)
            db.add(models.FoodEntry(raw_input="coffee", name="Coffee", category="food",
                                     consumed_at=datetime.combine(d, datetime.min.time())))
            db.add(models.FoodEntry(raw_input="coffee", name="Coffee", category="food",
                                     consumed_at=datetime.combine(d + timedelta(days=1), datetime.min.time())))
            db.add(models.FoodEntry(raw_input="lunch", name="Lunch", category="food", calories=cals,
                                     consumed_at=datetime.combine(d, datetime.min.time())))
        # Calories logged during the experiment window itself
        db.add(models.FoodEntry(raw_input="lunch", name="Lunch", category="food", calories=1500,
                                 consumed_at=datetime.combine(started, datetime.min.time())))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0,
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        confounds = json.loads(exp.confounds)
        assert confounds["avg_calories"] == {"baseline": 2100.0, "experiment": 1500.0}

    def test_confound_fields_stay_none_without_a_food_specific_baseline(self, db):
        exp = models.HealthExperiment(
            started_on="2026-03-23", text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0,
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, date.today())

        assert exp.confounds is None

    def test_falls_back_to_generic_baseline_with_fewer_than_2_present_weeks(self, db):
        base = date(2026, 3, 2)
        for i, w in enumerate([80.0, 80.7, 80.7, 81.4, 81.4]):
            _add_weight(db, (base + timedelta(days=7 * i)).isoformat(), w)
        db.commit()

        started = base + timedelta(days=28)
        weight_rows, _ = _rolling_obs(db, base + timedelta(days=35), started, 7)

        # Food logged in only ONE other window -- below the 2-window minimum for a
        # food-specific baseline, so the generic all-other-windows average wins.
        d = base + timedelta(days=7)
        db.add(models.FoodEntry(raw_input="coffee", name="Coffee", category="food",
                                 consumed_at=datetime.combine(d, datetime.min.time())))
        db.add(models.FoodEntry(raw_input="coffee", name="Coffee", category="food",
                                 consumed_at=datetime.combine(d + timedelta(days=1), datetime.min.time())))
        db.commit()

        exp = models.HealthExperiment(
            started_on=started.isoformat(), text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0,
        )
        db.add(exp)
        db.commit()

        _record_outcome(exp, db, base + timedelta(days=35))

        assert exp.food_baseline_weeks_n is None
        generic = sum(r["delta_per_day"] for r in weight_rows if r["window_start"] != started.isoformat()) / 3
        assert abs(exp.weight_baseline - generic) < 1e-6


def _fake_llm_client(payload):
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(content=json.dumps(payload)))]
    client = MagicMock()
    client.chat.completions.create.return_value = resp
    return client


class TestIsNearDuplicateHabitAction:
    """Direct unit tests for the keyword-overlap heuristic -- see
    TestGenerateExperimentRoutines' repeat-dedup tests below for how
    _generate_experiment actually wires this in. Only ever compares against OTHER
    generic-habit rows (no health_metric/workout_type/food_name/food_increase_name) --
    rows with any of those are a different experiment type and must never count."""

    def _recent(self, *, action=None, health_metric=None, workout_type=None,
                food_name=None, food_increase_name=None):
        return models.HealthExperiment(
            started_on="2019-12-30", text="t", action=action,
            health_metric=health_metric, workout_type=workout_type,
            food_name=food_name, food_increase_name=food_increase_name,
        )

    def test_near_identical_action_with_only_the_number_changed_is_a_duplicate(self):
        recent = [self._recent(action="Complete 2 more tasks than usual today")]
        assert _is_near_duplicate_habit_action(
            "Complete 3 more tasks than usual today", recent,
        ) is True

    def test_genuinely_different_action_is_not_a_duplicate(self):
        recent = [self._recent(action="Complete 2 more tasks than usual today")]
        assert _is_near_duplicate_habit_action("Meditate 15 minutes every day", recent) is False

    def test_no_recent_experiments_is_not_a_duplicate(self):
        assert _is_near_duplicate_habit_action("Meditate 15 minutes every day", []) is False

    def test_none_action_is_not_a_duplicate(self):
        recent = [self._recent(action="Complete 2 more tasks than usual today")]
        assert _is_near_duplicate_habit_action(None, recent) is False

    def test_a_recent_row_with_health_metric_is_never_compared_against(self):
        # That row is a Withings-metric experiment, not a generic habit -- it must not
        # feed into this heuristic even if its action text happens to overlap.
        recent = [self._recent(action="Walk 8,000 steps every day", health_metric="steps")]
        assert _is_near_duplicate_habit_action("Walk 8,000 steps every day", recent) is False

    def test_a_recent_row_with_workout_type_is_never_compared_against(self):
        recent = [self._recent(action="Row 2 mi every day", workout_type="row")]
        assert _is_near_duplicate_habit_action("Row 2 mi every day", recent) is False

    def test_a_recent_row_with_food_name_is_never_compared_against(self):
        recent = [self._recent(action="Cut out coffee entirely this week", food_name="coffee")]
        assert _is_near_duplicate_habit_action("Cut out coffee entirely this week", recent) is False

    def test_a_recent_row_with_food_increase_name_is_never_compared_against(self):
        recent = [self._recent(
            action="Eat 2 protein bars every day", food_increase_name="protein bar",
        )]
        assert _is_near_duplicate_habit_action("Eat 2 protein bars every day", recent) is False

    def test_partial_overlap_below_threshold_is_not_a_duplicate(self):
        recent = [self._recent(action="Read 2 books this week")]
        assert _is_near_duplicate_habit_action("Read before bed every night", recent) is False

    def test_checks_against_every_recent_row_not_just_the_first(self):
        recent = [
            self._recent(action="Row 2 mi every day", workout_type="row"),
            self._recent(action="Complete 2 more tasks than usual today"),
        ]
        assert _is_near_duplicate_habit_action(
            "Complete 3 more tasks than usual today", recent,
        ) is True


class TestGenerateExperimentRoutines:

    CORR = [{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}]

    def test_workout_routine_experiment_persists_fields(self, db):
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Row 2 miles every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "workout", "workout_type": "row",
            "workout_target_value": 2.0, "workout_unit": "mi",
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.workout_type == "row"
        assert exp.workout_target_value == 2.0
        assert exp.workout_unit == "mi"
        assert exp.health_metric is None
        assert exp.habit_id is not None
        assert exp.routine_type == "workout"

    def test_food_elimination_experiment_creates_auto_tracked_habit(self, db):
        for i in range(4):
            _add_food_named(db, "protein bar", days_ago=i * 5)  # 4 distinct days within 21
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Limit protein bar to 1x this week",
            "health_metric": None, "health_goal": None,
            "routine_type": "food", "food_name": "protein bar", "food_target_frequency": 1.0,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_name == "protein bar"
        assert exp.habit_id is not None
        habit = db.query(models.Habit).filter_by(id=exp.habit_id).first()
        assert habit.food_avoid_name == "protein bar"
        assert habit.food_avoid_target == 1.0
        assert habit.health_metric is None

    def test_unestablished_workout_type_is_discarded(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Cycle 5 miles",
            "health_metric": None, "health_goal": None,
            "routine_type": "workout", "workout_type": "cycle",
            "workout_target_value": 5.0, "workout_unit": "mi",
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.workout_type is None
        assert exp.workout_target_value is None
        # routine_type is persisted as-given for debugging, independent of
        # whether the workout_type it named was actually established.
        assert exp.routine_type == "workout"

    def test_llm_failure_falls_back_without_crashing(self, db):
        """A malformed/failed LLM call falls back to a safe canned experiment --
        routine_type must be initialized in that except branch too, or building the
        HealthExperiment row raises a NameError. No Withings steps data is seeded here,
        so the fallback can't compute a real step goal and uses the no-data-required
        walk habit instead (see _safe_fallback_experiment) -- it must still be a real,
        checkable habit, not an inert placeholder with no action/habit at all (a real
        live bug: the old canned fallback had action=None, so NO habit ever got
        created for it, even though its text read like a real computed target)."""
        broken_client = MagicMock()
        broken_client.chat.completions.create.side_effect = RuntimeError("boom")
        with patch("routers.correlations.llm_client", return_value=broken_client):
            exp = _generate_experiment(self.CORR, db)

        assert exp.routine_type is None
        assert exp.action == "Take a 20-minute walk every day"
        assert exp.habit_id is not None

    def test_llm_failure_is_logged_not_silently_swallowed(self, db, capsys):
        """Used to be a bare `except Exception:` with zero logging -- a real,
        deterministically-repeating failure (a reasoning model burning its whole token
        budget on chain-of-thought before ever reaching the JSON answer, truncating it
        every time) produced the same canned fallback experiment on every single
        regeneration with no trace in the logs to explain why."""
        broken_client = MagicMock()
        broken_client.chat.completions.create.side_effect = RuntimeError("boom")
        with patch("routers.correlations.llm_client", return_value=broken_client):
            _generate_experiment(self.CORR, db)

        output = capsys.readouterr().out
        assert "experiment generation error" in output
        assert "boom" in output

    def test_llm_call_requests_json_mode_and_low_reasoning_effort(self, db):
        """Both address the same root cause: a reasoning model (e.g. Groq's gpt-oss) can
        burn the entire max_tokens budget on its internal chain-of-thought -- a separate
        `reasoning` field, not mixed into `content` -- before ever writing the actual JSON
        answer, truncating `content` mid-string every time for a similar prompt. json_object
        mode also guards against stray prose/markdown fences around the JSON regardless."""
        payload = {
            "text": "t", "hypothesis": "h", "action": "Walk 8,000 steps every day",
            "health_metric": "steps", "health_goal": 8000,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        fake_client = _fake_llm_client(payload)
        with patch("routers.correlations.llm_client", return_value=fake_client), \
             patch("deps.LLM_MODEL", "openai/gpt-oss-120b"):
            _generate_experiment(self.CORR, db)

        call_kwargs = fake_client.chat.completions.create.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "low"
        assert call_kwargs["response_format"] == {"type": "json_object"}
        assert call_kwargs["max_tokens"] >= 600

    def test_habit_routine_clears_health_metric(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Meditate 15 min",
            "health_metric": "steps", "health_goal": 9000,
            "routine_type": "habit", "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric is None
        assert exp.health_goal is None
        assert exp.workout_type is None
        assert exp.action == "Meditate 15 min"

    def test_backstop_nudges_repeated_health_goal(self, db):
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t", health_metric="steps", health_goal=8000.0, status="dismissed",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Walk 8000 steps",
            "health_metric": "steps", "health_goal": 8000,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_goal == 9600.0

    def test_prompt_includes_established_routines_and_recent_experiments(self, db):
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t", health_metric="steps", health_goal=8000.0, status="dismissed",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": None,
            "health_metric": None, "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        fake_client = _fake_llm_client(payload)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Established routines" in sent_content
        assert "row" in sent_content
        assert "Recently tried" in sent_content
        assert "steps: 8000" in sent_content

    def test_food_routine_experiment_persists_fields(self, db):
        for i in range(4):
            _add_food_named(db, "coffee", days_ago=i * 5)
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Cut out coffee entirely this week",
            "health_metric": None, "health_goal": None,
            "routine_type": "food", "food_name": "coffee", "food_target_frequency": 0,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_name == "coffee"
        assert exp.food_target_frequency == 0
        assert exp.food_baseline_frequency is not None
        assert exp.health_metric is None
        assert exp.workout_type is None
        assert exp.habit_id is not None

    def test_unestablished_food_name_is_discarded(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Cut out donuts entirely this week",
            "health_metric": None, "health_goal": None,
            "routine_type": "food", "food_name": "donuts", "food_target_frequency": 0,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_name is None
        assert exp.food_target_frequency is None

    def test_repeated_food_name_is_dropped(self, db):
        for i in range(4):
            _add_food_named(db, "coffee", days_ago=i * 5)
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t", food_name="coffee",
            food_target_frequency=0, food_baseline_frequency=4.0, status="dismissed",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Cut out coffee entirely this week",
            "health_metric": None, "health_goal": None,
            "routine_type": "food", "food_name": "coffee", "food_target_frequency": 0,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_name is None
        assert exp.food_target_frequency is None

    def test_prompt_includes_frequently_eaten_foods(self, db):
        for i in range(4):
            _add_food_named(db, "coffee", days_ago=i * 5)
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": None,
            "health_metric": None, "health_goal": None,
            "routine_type": None, "food_name": None, "food_target_frequency": None,
        }
        fake_client = _fake_llm_client(payload)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Frequently eaten foods" in sent_content
        assert "coffee" in sent_content

    def test_food_increase_experiment_creates_auto_tracked_habit(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Eat 2 protein bars every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "food_increase", "food_increase_name": "protein bar",
            "food_increase_target": 2,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_increase_name == "protein bar"
        assert exp.food_increase_target == 2
        assert exp.food_name is None
        assert exp.health_metric is None
        assert exp.workout_type is None
        assert exp.habit_id is not None
        habit = db.query(models.Habit).filter_by(id=exp.habit_id).first()
        assert habit.food_increase_name == "protein bar"
        assert habit.food_increase_target == 2
        assert habit.food_avoid_name is None
        assert habit.health_metric is None

    def test_food_increase_target_out_of_range_is_discarded(self, db):
        # Target is a DAILY quantity now (cap 1-10) -- 15 protein bars in a day isn't a
        # sane target, so this should still be discarded under the new cap too.
        payload = {
            "text": "t", "hypothesis": "h", "action": "Eat 15 protein bars every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "food_increase", "food_increase_name": "protein bar",
            "food_increase_target": 15,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_increase_name is None
        assert exp.food_increase_target is None

    def test_repeated_food_increase_name_is_dropped(self, db):
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t", food_increase_name="protein bar",
            food_increase_target=4.0, status="dismissed",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Eat 4 protein bars every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "food_increase", "food_increase_name": "protein bar",
            "food_increase_target": 4,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_increase_name is None
        assert exp.food_increase_target is None

    def test_food_increase_dropped_when_same_food_was_recently_a_reduction(self, db):
        # A real live bug: the reduction (food_name) and increase (food_increase_name)
        # dedup checks used to be entirely independent, so the LLM could cycle "increase
        # protein bar" -> skip -> "decrease protein bar" -> skip -> "increase protein
        # bar" forever without either check ever seeing the other direction.
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t", food_name="protein bar",
            food_target_frequency=1.0, food_baseline_frequency=4.0, status="skipped",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Eat 6 protein bars every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "food_increase", "food_increase_name": "protein bar",
            "food_increase_target": 6,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_increase_name is None
        assert exp.food_increase_target is None

    def test_food_reduction_dropped_when_same_food_was_recently_an_increase(self, db):
        for i in range(4):
            _add_food_named(db, "protein bar", days_ago=i * 5)
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t", food_increase_name="protein bar",
            food_increase_target=6.0, status="skipped",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Limit protein bar to 1x this week",
            "health_metric": None, "health_goal": None,
            "routine_type": "food", "food_name": "protein bar", "food_target_frequency": 1.0,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_name is None
        assert exp.food_target_frequency is None

    def test_food_increase_dropped_when_repeat_is_two_skips_back_not_just_one(self, db):
        # Checked against ALL of `recent` (default limit=4), not just the single most
        # recent row -- a repeat skipped twice ago used to be invisible to the old
        # recent[0]-only check.
        db.add(models.HealthExperiment(
            started_on="2019-12-20", text="t", food_increase_name="protein bar",
            food_increase_target=4.0, status="skipped",
        ))
        db.add(models.HealthExperiment(
            started_on="2019-12-27", text="t", workout_type="row",
            workout_target_value=2.0, status="skipped",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Eat 6 protein bars every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "food_increase", "food_increase_name": "protein bar",
            "food_increase_target": 6,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.food_increase_name is None
        assert exp.food_increase_target is None

    def test_repeated_generic_habit_action_falls_back_to_safe_canned_experiment(self, db):
        # Generic routine_type="habit" experiments have no structured field to null out
        # a repeat -- a real live bug: "Complete 2 more tasks than usual today" repeated
        # week after week with only the number changed, since there was never ANY
        # deterministic backstop for this type (unlike food/food_increase/workout above).
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t",
            action="Complete 2 more tasks than usual today", status="skipped",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Complete 3 more tasks than usual today",
            "health_metric": None, "health_goal": None,
            "routine_type": "habit", "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        # Falls back to the same canned, safe experiment used for a failed LLM call --
        # not the repeated "tasks" action -- but that fallback must still be a real,
        # checkable habit (see _safe_fallback_experiment), not an inert placeholder.
        assert exp.action != "Complete 3 more tasks than usual today"
        assert exp.routine_type is None
        assert exp.habit_id is not None

    def test_different_generic_habit_action_is_not_treated_as_a_repeat(self, db):
        db.add(models.HealthExperiment(
            started_on="2019-12-30", text="t",
            action="Complete 2 more tasks than usual today", status="skipped",
        ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h", "action": "Meditate 15 minutes every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "habit", "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.action == "Meditate 15 minutes every day"


class TestMentionsUnsupportedCalorieTarget:
    """Unit tests for the regex backstop -- see TestGenerateExperimentUnsupportedCalorieTarget
    below for how _generate_experiment actually uses it."""

    def test_true_for_a_bare_kcal_target_with_no_structured_field(self):
        assert _mentions_unsupported_calorie_target(
            "Consume ~1,800 kcal daily", "If I eat 1800 kcal...", None, None,
        )

    def test_true_for_the_word_calories_with_no_structured_field(self):
        assert _mentions_unsupported_calorie_target(
            "Consume 300 fewer calories each day", None, None, None,
        )

    def test_false_when_health_metric_is_set(self):
        # Shouldn't happen in practice (health_metric only covers steps/fat_ratio/
        # weight), but a calorie number alongside a real structured field is backed by
        # something trackable either way -- never the case this backstop exists for.
        assert not _mentions_unsupported_calorie_target(
            "Walk 8,000 steps every day (aim for 1800 kcal)", None, "steps", None,
        )

    def test_false_when_routine_type_is_set(self):
        assert not _mentions_unsupported_calorie_target(
            "Cut out soda entirely this week (currently ~150 kcal/day)", None, None, "food",
        )

    def test_false_with_no_calorie_mention_at_all(self):
        assert not _mentions_unsupported_calorie_target(
            "Walk 8,000 steps every day", "If I walk more...", None, None,
        )

    def test_checks_hypothesis_too_not_just_action(self):
        assert _mentions_unsupported_calorie_target(
            None, "If I eat 1,500 calories a day, I expect to lose weight", None, None,
        )


class TestGenerateExperimentUnsupportedCalorieTarget:
    """avg_calories/avg_food_quality have no supported way to become a trackable
    experiment (see _UNSUPPORTED_EXPERIMENT_FACTOR_KEYS's docstring): no Habit field
    exists for an aggregate daily total, unlike steps/fat_ratio/weight (Withings) or a
    specific named food (food diary). A prior fix only gated these on food-logging
    volume, which a 2026-10-07 live-DB check showed was the wrong axis entirely -- a
    user who logs food almost daily still got repeat raw-kcal-target experiments. Now
    excluded unconditionally, with a regex backstop for when the LLM proposes one
    anyway despite having no correlation data to justify it."""

    CORR_WITH_CALORIES = [
        {"factor": "Daily calories", "factor_key": "avg_calories",
         "outcome": "Weight change", "outcome_unit": "kg/day",
         "r": -0.8, "p": 0.01, "n": 5, "scatter": []},
        {"factor": "Daily steps", "factor_key": "avg_steps",
         "outcome": "Weight change", "outcome_unit": "kg/day",
         "r": 0.3, "p": 0.2, "n": 10, "scatter": []},
    ]

    STEPS_PAYLOAD = {
        "text": "t", "hypothesis": "h", "action": "Walk 8,000 steps every day",
        "health_metric": "steps", "health_goal": 8000,
        "routine_type": None, "workout_type": None,
        "workout_target_value": None, "workout_unit": None,
    }

    def test_calorie_correlation_dropped_regardless_of_food_logging_history(self, db):
        # Logs food almost every day -- plenty of "baseline" by the old gate's
        # standard -- yet the factor must still never reach the prompt.
        for i in range(20):
            _add_food_named(db, f"meal{i}", days_ago=i)
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR_WITH_CALORIES, db, today=date.today())

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Daily calories" not in sent_content
        assert "Daily steps" in sent_content

    def test_dropping_the_only_correlation_falls_back_to_the_canned_experiment(self, db):
        corr = [self.CORR_WITH_CALORIES[0]]  # avg_calories only, no other factor to fall back to
        exp = _generate_experiment(corr, db, today=date.today())

        assert exp.action is None
        assert "at least 3 weeks of data" in exp.text

    def test_llm_proposing_a_raw_calorie_target_anyway_falls_back_to_the_canned_experiment(self, db):
        """Defense in depth: even with no calorie correlation data in the prompt, the
        LLM can still propose one out of its own general knowledge -- observed happening
        in practice. Must be discarded, not persisted."""
        payload = {
            "text": "t", "hypothesis": "h",
            "action": "Consume ~1,800 kcal daily (about 300 kcal more than my current intake)",
            "health_metric": None, "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        fake_client = _fake_llm_client(payload)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            exp = _generate_experiment(self.CORR_WITH_CALORIES, db, today=date.today())

        # Discarded -- but the safe fallback it lands on must still be a real, checkable
        # habit (see _safe_fallback_experiment), not an inert placeholder.
        assert "kcal" not in (exp.action or "")
        assert exp.habit_id is not None

    def test_a_genuinely_supported_experiment_is_not_discarded(self, db):
        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            exp = _generate_experiment(self.CORR_WITH_CALORIES, db, today=date.today())

        assert exp.action == "Walk 8,000 steps every day"
        assert exp.health_metric == "steps"


class TestStripRedundantActionDuration:
    """Unit tests for the regex backstop -- see TestGenerateExperimentRedundantDuration
    below for how _generate_experiment actually uses it. The app already shows an
    experiment's remaining days separately (_exp_to_dict's days_left), so restating the
    7-day duration inside "action" itself is pure redundancy, not new information --
    e.g. "do 3 sets of 8 push-ups each day for 7 days" (a real live example)."""

    def test_strips_trailing_each_day_for_n_days(self):
        assert _strip_redundant_action_duration(
            "Do 3 sets of 8 push-ups each day for 7 days"
        ) == "Do 3 sets of 8 push-ups each day"

    def test_strips_trailing_for_n_days_alone(self):
        assert _strip_redundant_action_duration(
            "Walk 8,000 steps every day for 7 days"
        ) == "Walk 8,000 steps every day"

    def test_strips_trailing_this_week(self):
        assert _strip_redundant_action_duration(
            "Row 2 mi every day this week"
        ) == "Row 2 mi every day"

    def test_strips_trailing_for_the_next_n_days(self):
        assert _strip_redundant_action_duration(
            "Meditate 10 minutes daily for the next 7 days."
        ) == "Meditate 10 minutes daily"

    def test_leaves_every_day_and_daily_untouched_when_no_duration_follows(self):
        # The frequency itself ("every day"/"daily") is real information, not redundant --
        # only a trailing restatement of the overall duration should ever be stripped.
        assert _strip_redundant_action_duration("Walk 8,000 steps every day") == "Walk 8,000 steps every day"
        assert _strip_redundant_action_duration("45 minutes of walking daily") == "45 minutes of walking daily"

    def test_leaves_an_unrelated_day_count_in_the_middle_of_the_sentence_untouched(self):
        assert _strip_redundant_action_duration(
            "Row 2 mi every day instead of your usual ~1.6 over the last 7 days"
        ) == "Row 2 mi every day instead of your usual ~1.6 over the last 7 days"

    def test_none_and_empty_pass_through_unchanged(self):
        assert _strip_redundant_action_duration(None) is None
        assert _strip_redundant_action_duration("") == ""

    def test_keeps_this_week_after_a_discrete_times_count(self):
        # "this week" here is load-bearing, not redundant -- it's what tells the reader
        # the count is a weekly total rather than a single day's target (a real live bug:
        # stripping it turned "Eat protein bar 10 times this week" into the dangerously
        # different "Eat protein bar 10 times").
        assert _strip_redundant_action_duration(
            "Eat protein bar 10 times this week"
        ) == "Eat protein bar 10 times this week"
        assert _strip_redundant_action_duration(
            "Read 2 books this week"
        ) == "Read 2 books this week"

    def test_still_strips_for_n_days_after_a_discrete_times_count(self):
        assert _strip_redundant_action_duration(
            "Eat protein bar 10 times for the next 7 days"
        ) == "Eat protein bar 10 times"


class TestGenerateExperimentRedundantDuration:

    CORR = [{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}]

    def test_persisted_action_has_the_redundant_duration_clause_stripped(self, db):
        payload = {
            "text": "t", "hypothesis": "h",
            "action": "Do 3 sets of 8 push-ups each day for 7 days",
            "health_metric": None, "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.action == "Do 3 sets of 8 push-ups each day"


class TestGenerateExperimentVarietySignals:
    """Integration coverage for the three new prompt sections _generate_experiment
    builds from _last_week_win/_top_past_winner/_neglected_workout_category -- each
    should appear in what's actually sent to the LLM under the right conditions, and
    stay out of each other's way (last-week-win takes priority over a past winner)."""

    CORR = [{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}]

    STEPS_PAYLOAD = {
        "text": "t", "hypothesis": "h", "action": "Walk 8,000 steps every day",
        "health_metric": "steps", "health_goal": 8000,
        "routine_type": None, "workout_type": None,
        "workout_target_value": None, "workout_unit": None,
    }

    def _dismissed(self, db, **kwargs):
        defaults = dict(started_on="2026-03-02", text="t", status="dismissed")
        defaults.update(kwargs)
        exp = models.HealthExperiment(**defaults)
        db.add(exp)
        db.commit()
        return exp

    def test_prompt_includes_last_week_win_section(self, db):
        self._dismissed(
            db, workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01, workout_unit="mi",
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Last week's experiment succeeded" in sent_content
        assert "row" in sent_content

    def test_prompt_includes_worth_revisiting_when_no_last_week_win(self, db):
        self._dismissed(
            db, started_on="2025-12-29", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        # 4 unrelated, more recent experiments -- pushes the row win outside
        # _top_past_winner's default exclude_recent=4 window, and the most recent one
        # (what _last_week_win checks) isn't itself a win, so "row" should surface
        # as a past winner worth revisiting instead.
        for i in range(4):
            self._dismissed(db, started_on=f"2026-04-{10 + i:02d}", health_metric="steps", health_goal=8000)

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Worth revisiting" in sent_content
        assert "row" in sent_content

    def test_worth_revisiting_omitted_when_last_week_already_won(self, db):
        """Priority: don't clutter the prompt with an older win when a fresher,
        stronger signal (last week's own success) already applies."""
        self._dismissed(
            db, started_on="2025-12-29", workout_type="row",
            workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        )
        self._dismissed(
            db, started_on="2026-04-06", health_metric="steps", health_goal=8000,
            habit_completion_rate=1.0, weight_delta=-0.05, weight_baseline=-0.01,
        )

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Last week's experiment succeeded" in sent_content
        assert "Worth revisiting" not in sent_content

    def test_prompt_includes_missing_category_note(self, db):
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "No established strength activity" in sent_content

    def test_missing_category_note_omitted_when_both_represented(self, db):
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
            _add_workout(db, "strength", 1, None, days_ago=i * 7 + 1)
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment(self.CORR, db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "No established" not in sent_content


class TestGenerateExperimentCategoryPreferences:
    """Integration coverage for the activity/diet/habits category toggle: disabled
    categories' source data must be stripped from the prompt (soft), an explicit
    prohibition note must name them, and a disabled "activity" experiment the LLM
    proposes anyway must still be discarded (hard backstop) -- see
    EXPERIMENT_CATEGORIES's docstring for why "habits" only gets the soft treatment."""

    CORR_WITH_ACTIVITY = [
        {"factor": "Daily steps", "factor_key": "avg_steps",
         "outcome": "Weight change", "outcome_unit": "kg/day",
         "r": 0.5, "p": 0.01, "n": 10, "scatter": []},
    ]

    STEPS_PAYLOAD = {
        "text": "t", "hypothesis": "h", "action": "Walk 8,000 steps every day",
        "health_metric": "steps", "health_goal": 8000,
        "routine_type": None, "workout_type": None,
        "workout_target_value": None, "workout_unit": None,
    }

    def _disable(self, db, *categories):
        db.add(models.AppSetting(
            key="health_experiment_disabled_categories", value=json.dumps(list(categories)),
        ))
        db.commit()

    def test_activity_correlation_factor_dropped_when_disabled(self, db):
        self._disable(db, "activity")
        fake_client = _fake_llm_client({
            "text": "t", "hypothesis": "h", "action": None,
            "health_metric": None, "health_goal": None, "routine_type": None,
        })
        with patch("routers.correlations.llm_client", return_value=fake_client):
            exp = _generate_experiment(self.CORR_WITH_ACTIVITY, db)

        # The only correlation factor was activity-only and got dropped -- same "nothing
        # left" fallback as having no correlations at all.
        assert exp.action is None
        assert "at least 3 weeks of data" in exp.text

    def test_established_workouts_hidden_when_activity_disabled(self, db):
        self._disable(db, "activity")
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Workout type" not in sent_content
        assert "No established strength activity" not in sent_content  # the gap note too

    def test_established_foods_hidden_when_diet_disabled(self, db):
        self._disable(db, "diet")
        for i in range(4):
            _add_food_named(db, "coffee", days_ago=i * 5)
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Frequently eaten foods" not in sent_content

    def test_established_habits_hidden_when_habits_disabled(self, db):
        self._disable(db, "habits")
        habit = models.Habit(name="Meditate 10 min", created_at=datetime.now(timezone.utc) - timedelta(days=30))
        db.add(habit)
        db.commit()
        for i in range(10):
            check_habit_row(db, habit.id, date.today() - timedelta(days=i))

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Meditate 10 min" not in sent_content

    def test_disabled_categories_note_lists_the_right_categories(self, db):
        self._disable(db, "diet", "habits")
        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "do NOT propose an experiment in diet, habits" in sent_content

    def test_food_increase_proposed_anyway_is_discarded_when_diet_disabled(self, db):
        """food_increase has no established-list gate the way routine_type="food" does
        (there's no "must be in established_foods_by_name" check -- it's allowed to name
        ANY food), so unlike workout/food it needs its own explicit hard-backstop check
        rather than inheriting one structurally. An LLM proposing it anyway despite the
        prompt's prohibition must still fall back to the canned experiment, not persist."""
        self._disable(db, "diet")
        payload = {
            "text": "t", "hypothesis": "h", "action": "Eat 4 protein bars every day",
            "health_metric": None, "health_goal": None,
            "routine_type": "food_increase", "food_increase_name": "protein bar",
            "food_increase_target": 4,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        assert exp.food_increase_name is None
        assert exp.routine_type is None
        # "diet" being disabled doesn't affect "activity" -- the fallback should still
        # land on a real, checkable habit (no Withings data seeded here, so the
        # no-data-required walk habit, not a food/diet-related one).
        assert exp.action is not None
        assert exp.habit_id is not None
        assert "protein bar" not in exp.text.lower()

    def test_no_disabled_categories_note_when_nothing_disabled(self, db):
        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Disabled by user preference" not in sent_content

    def test_activity_proposed_anyway_is_discarded_when_disabled(self, db):
        """Defense in depth: an LLM proposing a health_metric target despite activity
        being disabled (and no established-workout data ever shown to justify one)
        must still be discarded, not persisted -- same posture as the calorie backstop."""
        self._disable(db, "activity")
        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)  # health_metric="steps" anyway
        with patch("routers.correlations.llm_client", return_value=fake_client):
            exp = _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        # Unlike the diet-disabled case above, there's no other category to fall back to
        # here (_safe_fallback_experiment's only non-inert option is a walk/steps habit,
        # which IS "activity") -- so this one stays a fully inert placeholder, no habit.
        assert exp.action is None
        assert exp.health_metric is None
        assert exp.habit_id is None
        assert exp.habit_id is None

    def test_last_week_win_skipped_when_its_category_is_disabled(self, db):
        self._disable(db, "activity")
        db.add(models.HealthExperiment(
            started_on="2026-03-02", text="t", status="dismissed",
            workout_type="row", workout_baseline_avg=1.0, workout_experiment_avg=2.0,
            workout_target_value=2.0, workout_p=0.01,
            weight_delta=-0.05, weight_baseline=-0.01,
        ))
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "Last week's experiment succeeded" not in sent_content

    def test_missing_category_note_requires_activity_enabled(self, db):
        self._disable(db, "activity")
        for i in range(4):
            _add_workout(db, "row", 1.5, "mi", days_ago=i * 7)
        db.commit()

        fake_client = _fake_llm_client(self.STEPS_PAYLOAD)
        with patch("routers.correlations.llm_client", return_value=fake_client):
            _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        sent_content = fake_client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "No established strength activity" not in sent_content

    def test_habit_type_response_still_allowed_when_only_habits_disabled(self, db):
        """"habits" is soft-enforced only -- a routine_type="habit" response must still
        persist even with "habits" disabled, since that mechanism also serves the
        (enabled) activity-category gap-fill suggestion and the two can't be reliably
        told apart from the persisted record alone (see EXPERIMENT_CATEGORIES's
        docstring)."""
        self._disable(db, "habits")
        fake_client = _fake_llm_client({
            "text": "t", "hypothesis": "h", "action": "Do one 20-minute strength session daily",
            "health_metric": None, "health_goal": None, "routine_type": "habit",
            "workout_type": None, "workout_target_value": None, "workout_unit": None,
        })
        with patch("routers.correlations.llm_client", return_value=fake_client):
            exp = _generate_experiment([{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}], db)

        assert exp.action == "Do one 20-minute strength session daily"
        assert exp.habit_id is not None


class TestRecentAvgSteps:

    def test_averages_steps_over_the_trailing_window(self, db):
        today = date(2026, 6, 20)
        for i, v in enumerate([5000.0, 6000.0, 7000.0]):
            db.add(models.WithingsMeasurement(
                date=(today - timedelta(days=i)).isoformat(), metric="steps", value=v,
            ))
        db.commit()

        assert _recent_avg_steps(db, today, days=28) == 6000.0

    def test_ignores_measurements_outside_the_window(self, db):
        today = date(2026, 6, 20)
        db.add(models.WithingsMeasurement(date=(today - timedelta(days=5)).isoformat(), metric="steps", value=8000.0))
        db.add(models.WithingsMeasurement(date=(today - timedelta(days=40)).isoformat(), metric="steps", value=1000.0))
        db.commit()

        assert _recent_avg_steps(db, today, days=28) == 8000.0

    def test_ignores_other_metrics(self, db):
        today = date(2026, 6, 20)
        db.add(models.WithingsMeasurement(date=today.isoformat(), metric="weight", value=80.0))
        db.commit()

        assert _recent_avg_steps(db, today, days=28) is None

    def test_returns_none_with_no_step_data(self, db):
        assert _recent_avg_steps(db, date(2026, 6, 20), days=28) is None


class TestSafeFallbackExperiment:
    """Direct unit tests for the helper _generate_experiment falls back to on ANY
    failure path -- a genuine LLM call error, an unsupported-calorie-target rejection,
    a disabled-category rejection, or a repeated-generic-habit rejection (see each of
    their own raise sites in _generate_experiment). A real live bug: this used to be a
    bare static string with action=None, which meant NO habit ever got created for it
    (habit creation is gated on `if action:`) -- so the user saw an experiment whose text
    literally claimed a computed 10%-over-average step target, with nothing underneath
    it to actually check off or verify. These tests pin down exactly what gets returned
    in each case so that contract can't silently regress back to an inert placeholder."""

    ALL_CATEGORIES = {"activity", "diet", "habits"}

    def test_computes_a_real_goal_from_recent_step_average_when_data_exists(self, db):
        today = date(2026, 6, 20)
        for i in range(14):
            db.add(models.WithingsMeasurement(
                date=(today - timedelta(days=i)).isoformat(), metric="steps", value=6000.0,
            ))
        db.commit()

        text, hypothesis, action, health_metric, health_goal = _safe_fallback_experiment(
            db, today, self.ALL_CATEGORIES,
        )

        assert health_metric == "steps"
        assert health_goal == 6600.0  # 6000 * 1.10
        assert "6,600" in action
        assert action  # truthy -- _generate_experiment's habit creation is gated on this
        assert "6,600" in text
        assert hypothesis

    def test_falls_back_to_a_no_data_habit_when_no_step_data_exists(self, db):
        text, hypothesis, action, health_metric, health_goal = _safe_fallback_experiment(
            db, date(2026, 6, 20), self.ALL_CATEGORIES,
        )

        assert health_metric is None
        assert health_goal is None
        assert action  # still a real, checkable habit -- not an inert placeholder
        assert text
        assert hypothesis

    def test_stays_fully_inert_when_activity_is_disabled(self, db):
        # Even with real step data on hand, a disabled "activity" category must not
        # leak through this fallback -- same posture as the calorie/food-increase
        # category backstops elsewhere in this file. There's no other universally
        # safe, data-independent suggestion to fall back to instead.
        today = date(2026, 6, 20)
        for i in range(14):
            db.add(models.WithingsMeasurement(
                date=(today - timedelta(days=i)).isoformat(), metric="steps", value=6000.0,
            ))
        db.commit()

        text, hypothesis, action, health_metric, health_goal = _safe_fallback_experiment(
            db, today, {"diet", "habits"},
        )

        assert action is None
        assert health_metric is None
        assert health_goal is None
        assert text  # still shows SOMETHING on the page, just nothing to act on

    def test_every_non_inert_branch_produces_something_the_caller_will_actually_track(self, db):
        """Belt-and-suspenders: whatever this returns, if action is truthy it must come
        with enough to be useful -- either a real health_metric+health_goal pair, or
        nothing (a plain manually-checkable habit is fine too, but never a goal without
        its metric or vice versa)."""
        today = date(2026, 6, 20)
        for seeded in (True, False):
            if seeded:
                db.add(models.WithingsMeasurement(date=today.isoformat(), metric="steps", value=5000.0))
                db.commit()
            text, hypothesis, action, health_metric, health_goal = _safe_fallback_experiment(
                db, today, self.ALL_CATEGORIES,
            )
            assert action
            assert (health_metric is None) == (health_goal is None)


class TestMineAbsoluteMetricGoalFromText:
    """Unit tests for the fat_ratio/weight mirror of _mine_step_goal_from_text's text
    mining -- see TestGenerateExperimentAbsoluteMetricGoalFallback below for how
    _generate_experiment actually wires this in. Until this existed, a fat_ratio/weight
    experiment with a missing JSON health_goal silently created a habit with no number
    to check against at all -- the same "looks trackable but isn't" bug as the steps
    case, just reachable straight from the LLM's own response rather than only through
    the failure/backstop fallback path."""

    def test_existing_goal_passes_through_unchanged(self):
        assert _mine_absolute_metric_goal_from_text(
            "Reduce body fat to 18%", "h", "fat_ratio", 18.0,
        ) == 18.0

    def test_mines_fat_ratio_percentage_from_action_text(self):
        assert _mine_absolute_metric_goal_from_text(
            "Reduce body fat to 18%", "h", "fat_ratio", None,
        ) == 18.0

    def test_mines_fat_ratio_percentage_from_hypothesis_when_action_has_none(self):
        assert _mine_absolute_metric_goal_from_text(
            "Focus on body composition", "Get down to 18% body fat", "fat_ratio", None,
        ) == 18.0

    def test_implausible_fat_ratio_percentage_is_rejected(self):
        assert _mine_absolute_metric_goal_from_text(
            "Reduce body fat to 95%", "h", "fat_ratio", None,
        ) is None

    def test_no_percentage_anywhere_returns_none(self):
        assert _mine_absolute_metric_goal_from_text(
            "Reduce body fat", "Just generally eat better", "fat_ratio", None,
        ) is None

    def test_mines_weight_in_pounds_from_action_text(self):
        assert _mine_absolute_metric_goal_from_text(
            "Get down to 165 lbs", "h", "weight", None,
        ) == 165.0

    def test_mines_weight_in_kg(self):
        assert _mine_absolute_metric_goal_from_text(
            "Get down to 75 kg", "h", "weight", None,
        ) == 75.0

    def test_implausible_weight_is_rejected(self):
        assert _mine_absolute_metric_goal_from_text(
            "Get down to 9000 lbs", "h", "weight", None,
        ) is None

    def test_steps_metric_is_not_handled_by_this_function(self):
        # Steps has its own dedicated mining (_mine_step_goal_from_text, which also
        # needs a recent average to resolve a relative target) -- this function must
        # not accidentally also match a stray number for it.
        assert _mine_absolute_metric_goal_from_text(
            "Walk 8,000 steps every day", "h", "steps", None,
        ) is None

    def test_none_health_metric_returns_none(self):
        assert _mine_absolute_metric_goal_from_text("Some action", "h", None, None) is None


class TestGenerateExperimentAbsoluteMetricGoalFallback:
    """Integration coverage for how _generate_experiment wires _mine_absolute_metric_goal_from_text
    in: a goal-less fat_ratio/weight proposal must either recover a real number from the
    prose, or be nulled out entirely -- never persisted as a goal-less, untrackable
    target."""

    CORR = [{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}]

    def test_recovers_fat_ratio_goal_from_action_text_when_json_goal_is_missing(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Reduce body fat to 18%",
            "health_metric": "fat_ratio", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric == "fat_ratio"
        assert exp.health_goal == 18.0
        assert exp.habit_id is not None

    def test_recovers_weight_goal_from_action_text_when_json_goal_is_missing(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Get down to 165 lbs",
            "health_metric": "weight", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric == "weight"
        assert exp.health_goal == 165.0
        assert exp.habit_id is not None

    def test_fat_ratio_with_no_recoverable_goal_is_nulled_not_persisted_goalless(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Improve body composition",
            "health_metric": "fat_ratio", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        # health_metric must never end up set without a health_goal to go with it --
        # that combination is an untrackable experiment, worse than having neither.
        assert exp.health_metric is None
        assert exp.health_goal is None

    def test_weight_with_no_recoverable_goal_is_nulled_not_persisted_goalless(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Focus on losing weight",
            "health_metric": "weight", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric is None
        assert exp.health_goal is None

    def test_explicit_json_goal_is_trusted_without_needing_text_mining(self, db):
        payload = {
            "text": "t", "hypothesis": "h", "action": "Reduce body fat to 18%",
            "health_metric": "fat_ratio", "health_goal": 18.0,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric == "fat_ratio"
        assert exp.health_goal == 18.0


class TestGenerateExperimentStepGoalFallback:
    """The LLM is instructed to always give a concrete step number, but sometimes proposes
    a relative percentage instead (e.g. "increase your daily step count by 10% compared to
    your recent average") with no number anywhere in action or hypothesis -- previously this
    meant health_metric/health_goal both ended up null (no auto-tracked goal at all) even
    though the intent -- and the data needed to compute a real number -- was right there."""

    CORR = [{"factor": "x", "outcome": "y", "r": 0.5, "p": 0.01, "n": 10}]

    def test_percentage_only_action_computes_a_real_goal_from_recent_average(self, db):
        for i in range(14):
            db.add(models.WithingsMeasurement(
                date=(date.today() - timedelta(days=i)).isoformat(), metric="steps", value=6000.0,
            ))
        db.commit()

        payload = {
            "text": "t",
            "hypothesis": "More consistent movement should correlate with better weight outcomes.",
            "action": "Try increasing your daily step count by 10% compared to your recent average.",
            "health_metric": "steps", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric == "steps"
        assert exp.health_goal == 6600.0  # 6000 * 1.10

    def test_singular_step_phrasing_is_still_recognized(self, db):
        """Both the "steps" mention-detection and the number-extraction regex used to be
        hardcoded to the plural -- "9,000 step target" (singular, number directly adjacent)
        previously matched neither."""
        payload = {
            "text": "t", "hypothesis": "h",
            "action": "Hit a 9,000 step target every day.",
            "health_metric": None, "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric == "steps"
        assert exp.health_goal == 9000.0

    def test_percentage_with_no_recent_step_data_leaves_goal_unset(self, db):
        """No Withings step data at all to compute a relative target from -- must not crash,
        and must not invent a number out of nothing."""
        payload = {
            "text": "t", "hypothesis": "No steps data on hand.",
            "action": "Try increasing your daily step count by 10% compared to your recent average.",
            "health_metric": "steps", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_metric is None
        assert exp.health_goal is None

    def test_absolute_number_still_takes_priority_over_a_percentage_in_the_same_text(self, db):
        for i in range(7):
            db.add(models.WithingsMeasurement(
                date=(date.today() - timedelta(days=i)).isoformat(), metric="steps", value=6000.0,
            ))
        db.commit()

        payload = {
            "text": "t", "hypothesis": "h",
            "action": "Walk 8,000 steps every day (about 10% more than usual).",
            "health_metric": "steps", "health_goal": None,
            "routine_type": None, "workout_type": None,
            "workout_target_value": None, "workout_unit": None,
        }
        with patch("routers.correlations.llm_client", return_value=_fake_llm_client(payload)):
            exp = _generate_experiment(self.CORR, db)

        assert exp.health_goal == 8000.0


class TestCheckHabitForWorkout:

    def _active_experiment(self, db, workout_type="row", habit_id=None, started_on=None):
        exp = models.HealthExperiment(
            started_on=started_on or date(2026, 6, 20).isoformat(), text="t", status="active",
            workout_type=workout_type, workout_target_value=2.0, workout_unit="mi",
            habit_id=habit_id,
        )
        db.add(exp)
        db.commit()
        return exp

    def _habit(self, db, name="🧪 Row 2 miles", archived=False):
        habit = models.Habit(name=name, archived=archived)
        db.add(habit)
        db.commit()
        return habit

    def test_matching_active_experiment_checks_the_linked_habit(self, db):
        habit = self._habit(db)
        self._active_experiment(db, workout_type="row", habit_id=habit.id)

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is not None
        assert result.id == habit.id
        completion = db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date="2026-06-20",
        ).first()
        assert completion is not None

    def test_no_active_experiment_is_a_noop(self, db):
        habit = self._habit(db)
        self._active_experiment(db, workout_type="row", habit_id=habit.id)
        db.query(models.HealthExperiment).update({"status": "dismissed"})
        db.commit()

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_workout_type_mismatch_is_a_noop(self, db):
        habit = self._habit(db)
        self._active_experiment(db, workout_type="row", habit_id=habit.id)

        result = check_habit_for_workout(db, "run", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_already_checked_today_is_idempotent(self, db):
        habit = self._habit(db)
        self._active_experiment(db, workout_type="row", habit_id=habit.id)
        db.add(models.HabitCompletion(habit_id=habit.id, date="2026-06-20"))
        db.commit()

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is not None
        assert db.query(models.HabitCompletion).filter_by(habit_id=habit.id).count() == 1

    def test_no_linked_habit_is_a_noop(self, db):
        self._active_experiment(db, workout_type="row", habit_id=None)

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_archived_habit_is_a_noop(self, db):
        habit = self._habit(db, archived=True)
        self._active_experiment(db, workout_type="row", habit_id=habit.id)

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_missing_habit_row_is_a_noop(self, db):
        self._active_experiment(db, workout_type="row", habit_id=9999)

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_matches_regardless_of_started_on(self, db):
        """Matching is on status + workout_type alone -- at most one experiment is ever
        active at a time (enforced by a partial unique index), so there's nothing else an
        active workout-type experiment could be other than "the current one," regardless
        of when it started. Confirms the simplified lookup (no more week-string
        comparison) still matches correctly rather than silently requiring one."""
        habit = self._habit(db)
        self._active_experiment(db, workout_type="row", habit_id=habit.id, started_on="2019-12-30")

        result = check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert result is not None
        assert result.id == habit.id


class TestCheckWorkoutForHabit:
    """The mirror direction of TestCheckHabitForWorkout: checking off the habit should
    auto-log a workout at the experiment's target value (the "row 1.2 miles" bug report
    this was built for -- checking the habit never touched workout logs at all)."""

    def _active_experiment(self, db, workout_type="row", habit_id=None, started_on=None,
                            target_value=1.2, unit="mile", action="Row 1.2 miles"):
        exp = models.HealthExperiment(
            started_on=started_on or date(2026, 6, 20).isoformat(), text="t", status="active",
            action=action, workout_type=workout_type, workout_target_value=target_value,
            workout_unit=unit, habit_id=habit_id,
        )
        db.add(exp)
        db.commit()
        return exp

    def _habit(self, db, name="🧪 Row 1.2 miles", archived=False):
        habit = models.Habit(name=name, archived=archived)
        db.add(habit)
        db.commit()
        return habit

    def test_logs_a_workout_at_the_target_value(self, db):
        habit = self._habit(db)
        self._active_experiment(db, habit_id=habit.id)

        entry = check_workout_for_habit(db, habit.id, date(2026, 6, 20))

        assert entry is not None
        assert entry.type == "row"
        assert entry.value == 1.2
        assert entry.unit == "mile"
        assert entry.logged_at.date() == date(2026, 6, 20)

    def test_no_active_experiment_is_a_noop(self, db):
        habit = self._habit(db)
        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        assert result is None
        assert db.query(models.WorkoutEntry).count() == 0

    def test_habit_not_linked_to_this_experiment_is_a_noop(self, db):
        habit = self._habit(db)
        other_habit = self._habit(db, name="other")
        self._active_experiment(db, habit_id=other_habit.id)

        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        assert result is None
        assert db.query(models.WorkoutEntry).count() == 0

    def test_experiment_without_a_workout_type_is_a_noop(self, db):
        """A plain habit/Withings-metric experiment shouldn't ever auto-log a
        workout, even if it happens to have a habit_id."""
        habit = self._habit(db)
        db.add(models.HealthExperiment(
            started_on=date(2026, 6, 20).isoformat(), text="t", status="active",
            habit_id=habit.id,
        ))
        db.commit()

        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        assert result is None
        assert db.query(models.WorkoutEntry).count() == 0

    def test_matches_regardless_of_started_on(self, db):
        """Same reasoning as TestCheckHabitForWorkout's equivalent test: matching is on
        status + habit_id alone, with no week/date comparison left to require agreement
        on when the experiment started."""
        habit = self._habit(db)
        self._active_experiment(db, habit_id=habit.id, started_on="2019-12-30")

        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        assert result is not None
        assert result.type == "row"

    def test_dismissed_experiment_is_a_noop(self, db):
        habit = self._habit(db)
        exp = self._active_experiment(db, habit_id=habit.id)
        exp.status = "dismissed"
        db.commit()

        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        assert result is None
        assert db.query(models.WorkoutEntry).count() == 0

    def test_a_real_workout_already_logged_today_takes_precedence(self, db):
        habit = self._habit(db)
        self._active_experiment(db, habit_id=habit.id)
        db.add(models.WorkoutEntry(
            type="row", value=2.5, unit="mi", raw_input="rowed 2.5 mi",
            logged_at=datetime(2026, 6, 20, 9, 0),
        ))
        db.commit()

        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))

        assert result is None
        entries = db.query(models.WorkoutEntry).all()
        assert len(entries) == 1
        assert entries[0].value == 2.5  # the real entry, untouched

    def test_does_not_double_log_if_called_twice(self, db):
        habit = self._habit(db)
        self._active_experiment(db, habit_id=habit.id)

        first = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        second = check_workout_for_habit(db, habit.id, date(2026, 6, 20))

        assert first is not None
        assert second is None
        assert db.query(models.WorkoutEntry).count() == 1

    def test_a_matching_workout_from_a_different_day_does_not_block_todays_autolog(self, db):
        habit = self._habit(db)
        self._active_experiment(db, habit_id=habit.id)
        db.add(models.WorkoutEntry(
            type="row", value=1.2, unit="mi", raw_input="rowed yesterday",
            logged_at=datetime(2026, 6, 19, 9, 0),
        ))
        db.commit()

        result = check_workout_for_habit(db, habit.id, date(2026, 6, 20))
        assert result is not None
        assert db.query(models.WorkoutEntry).count() == 2


class TestCheckFoodAvoidanceHabits:
    """check_food_avoidance_habits is the mirror-image of check_habit_for_workout: it
    auto-checks a food-elimination habit for trailing days the target food was NOT logged,
    since absence can't be reacted to as an event the way a WorkoutEntry can be."""

    def _habit(self, db, food_avoid_name="protein bar", food_avoid_target=1.0, archived=False):
        habit = models.Habit(
            name="🧪 Limit protein bar", archived=archived,
            food_avoid_name=food_avoid_name, food_avoid_target=food_avoid_target,
        )
        db.add(habit)
        db.commit()
        return habit

    def _experiment(self, db, habit_id, food_name="protein bar", started_on=None):
        exp = models.HealthExperiment(
            started_on=started_on or date(2026, 6, 15).isoformat(), text="t", status="active",
            food_name=food_name, food_target_frequency=1.0, habit_id=habit_id,
        )
        db.add(exp)
        db.commit()
        return exp

    def _food_entry(self, db, name, on_date: date):
        db.add(models.FoodEntry(
            raw_input=name, name=name, category="food",
            consumed_at=datetime.combine(on_date, datetime.min.time()).replace(hour=12),
        ))
        db.commit()

    def test_checks_off_trailing_days_the_food_was_not_logged(self, db):
        habit = self._habit(db)
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=5)  # comfortably within the window, 3 trailing days available

        check_food_avoidance_habits(db, today)

        for days_back in range(1, 4):
            day_str = (today - timedelta(days=days_back)).isoformat()
            assert db.query(models.HabitCompletion).filter_by(
                habit_id=habit.id, date=day_str,
            ).first() is not None

    def test_does_not_check_today(self, db):
        habit = self._habit(db)
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=5)

        check_food_avoidance_habits(db, today)

        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=today.isoformat(),
        ).first() is None

    def test_a_day_the_food_was_logged_is_not_checked(self, db):
        habit = self._habit(db)
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=5)
        ate_on = today - timedelta(days=1)
        self._food_entry(db, "protein bar", ate_on)

        check_food_avoidance_habits(db, today)

        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=ate_on.isoformat(),
        ).first() is None
        # the other trailing days, with nothing logged, still get checked
        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=(today - timedelta(days=2)).isoformat(),
        ).first() is not None

    def test_food_match_is_case_insensitive(self, db):
        habit = self._habit(db, food_avoid_name="protein bar")
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=5)
        ate_on = today - timedelta(days=1)
        self._food_entry(db, "Protein Bar", ate_on)

        check_food_avoidance_habits(db, today)

        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=ate_on.isoformat(),
        ).first() is None

    def test_lookback_does_not_cross_before_the_experiment_started(self, db):
        habit = self._habit(db)
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=1)  # only 1 day into the experiment's window

        check_food_avoidance_habits(db, today)

        # today - 1 == started_on: in-bounds, gets checked
        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=started.isoformat(),
        ).first() is not None
        # today - 2 / today - 3 fall before the experiment existed: must not be touched
        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=(started - timedelta(days=1)).isoformat(),
        ).first() is None
        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=(started - timedelta(days=2)).isoformat(),
        ).first() is None

    def test_archived_habit_is_left_alone(self, db):
        habit = self._habit(db, archived=True)
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=5)

        check_food_avoidance_habits(db, today)

        assert db.query(models.HabitCompletion).count() == 0

    def test_already_checked_day_is_left_alone(self, db):
        habit = self._habit(db)
        started = date(2026, 6, 15)
        self._experiment(db, habit.id, started_on=started.isoformat())
        today = started + timedelta(days=5)
        pre_checked = (today - timedelta(days=1)).isoformat()
        db.add(models.HabitCompletion(habit_id=habit.id, date=pre_checked))
        db.commit()

        check_food_avoidance_habits(db, today)

        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date=pre_checked,
        ).count() == 1

    def test_regular_habit_without_food_avoid_name_is_untouched(self, db):
        habit = models.Habit(name="Read 30 minutes")
        db.add(habit)
        db.commit()

        check_food_avoidance_habits(db, date(2026, 6, 25))

        assert db.query(models.HabitCompletion).count() == 0


class TestCheckHabitForFood:
    """check_habit_for_food is the positive-presence mirror of check_food_avoidance_habits
    (matches on Habit.food_increase_name directly, same as that function matches on
    food_avoid_name -- not through an active HealthExperiment row, unlike
    check_habit_for_workout) -- and the mirror of check_habit_for_workout in that it's a
    positive event, so it can react the moment a matching FoodEntry is logged rather than
    needing a daily absence sweep. food_increase_target is a DAILY quantity (see
    models.py's docstring), so -- unlike check_habit_for_workout's type-only match --
    this counts today's matching FoodEntry rows against the target rather than checking
    off on the first match regardless of target."""

    def _habit(self, db, food_increase_name="protein bar", food_increase_target=1.0, archived=False):
        habit = models.Habit(
            name="🧪 Eat 1 protein bar every day", archived=archived,
            food_increase_name=food_increase_name, food_increase_target=food_increase_target,
        )
        db.add(habit)
        db.commit()
        return habit

    def _food_entry(self, db, name, on_date: date):
        db.add(models.FoodEntry(
            raw_input=name, name=name, category="food",
            consumed_at=datetime.combine(on_date, datetime.min.time()).replace(hour=12),
        ))
        db.commit()

    def test_matching_food_name_checks_the_linked_habit(self, db):
        habit = self._habit(db)
        self._food_entry(db, "protein bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is not None
        assert result.id == habit.id
        completion = db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date="2026-06-20",
        ).first()
        assert completion is not None

    def test_match_is_case_insensitive(self, db):
        habit = self._habit(db, food_increase_name="protein bar")
        self._food_entry(db, "Protein Bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "Protein Bar", date(2026, 6, 20))

        assert result is not None
        assert result.id == habit.id

    def test_non_matching_food_name_is_a_noop(self, db):
        habit = self._habit(db)
        self._food_entry(db, "banana", date(2026, 6, 20))

        result = check_habit_for_food(db, "banana", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_no_food_increase_habit_is_a_noop(self, db):
        self._food_entry(db, "protein bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_archived_habit_is_a_noop(self, db):
        self._habit(db, archived=True)
        self._food_entry(db, "protein bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_already_checked_today_is_idempotent(self, db):
        habit = self._habit(db)
        self._food_entry(db, "protein bar", date(2026, 6, 20))
        db.add(models.HabitCompletion(habit_id=habit.id, date="2026-06-20"))
        db.commit()

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is not None
        assert db.query(models.HabitCompletion).filter_by(habit_id=habit.id).count() == 1

    def test_below_daily_target_does_not_check_off(self, db):
        # A real live bug this fixes: the old version checked off on the FIRST matching
        # entry regardless of target, so a target of "eat 2 protein bars" was satisfied
        # after logging just one.
        self._habit(db, food_increase_target=2.0)
        self._food_entry(db, "protein bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0

    def test_reaching_daily_target_checks_off(self, db):
        habit = self._habit(db, food_increase_target=2.0)
        self._food_entry(db, "protein bar", date(2026, 6, 20))
        self._food_entry(db, "protein bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is not None
        assert db.query(models.HabitCompletion).filter_by(
            habit_id=habit.id, date="2026-06-20",
        ).first() is not None

    def test_only_todays_entries_count_toward_the_daily_target(self, db):
        self._habit(db, food_increase_target=2.0)
        self._food_entry(db, "protein bar", date(2026, 6, 19))  # yesterday -- doesn't count
        self._food_entry(db, "protein bar", date(2026, 6, 20))

        result = check_habit_for_food(db, "protein bar", date(2026, 6, 20))

        assert result is None
        assert db.query(models.HabitCompletion).count() == 0


class TestCheckHabitRowWorkoutAutoLogWiring:
    """check_habit_row is the single place this gets wired in (see its from_workout
    docstring) -- these confirm the manual path triggers it and the workout-triggered
    path doesn't loop back and double-log itself."""

    def _linked_habit_and_experiment(self, db):
        habit = models.Habit(name="🧪 Row 1.2 miles")
        db.add(habit)
        db.commit()
        db.add(models.HealthExperiment(
            started_on=date(2026, 6, 20).isoformat(), text="t", status="active",
            action="Row 1.2 miles", workout_type="row", workout_target_value=1.2,
            workout_unit="mile", habit_id=habit.id,
        ))
        db.commit()
        return habit

    def test_manual_checkoff_auto_logs_the_linked_workout(self, db):
        habit = self._linked_habit_and_experiment(db)

        check_habit_row(db, habit.id, date(2026, 6, 20))

        entries = db.query(models.WorkoutEntry).all()
        assert len(entries) == 1
        assert entries[0].type == "row"
        assert entries[0].value == 1.2

    def test_workout_triggered_checkoff_does_not_double_log(self, db):
        habit = self._linked_habit_and_experiment(db)

        check_habit_for_workout(db, "row", date(2026, 6, 20))

        assert db.query(models.WorkoutEntry).count() == 0

    def test_already_completed_today_does_not_re_trigger_the_autolog(self, db):
        """Re-checking an already-completed habit today is a no-op for the completion
        itself, and must not attempt a second auto-log alongside it."""
        habit = self._linked_habit_and_experiment(db)
        check_habit_row(db, habit.id, date(2026, 6, 20))
        assert db.query(models.WorkoutEntry).count() == 1

        check_habit_row(db, habit.id, date(2026, 6, 20))
        assert db.query(models.WorkoutEntry).count() == 1


class TestGetOrGenerateActiveExperimentRace:
    """_generate_experiment's own re-check (status="active" immediately before insert)
    only protects a caller against stale state it already read -- it can't stop two
    callers from both passing that re-check before either commits (e.g. the hourly
    telegram.scheduler.check_new_experiment tick landing at the same moment as a
    Health-page visit). The partial unique index on status="active" is what actually
    prevents two active rows existing; get_or_generate_active_experiment must catch the
    resulting IntegrityError from the race's loser and hand back the winner's row
    instead of letting it crash the request."""

    def test_integrity_error_from_a_concurrent_winner_returns_their_row_instead_of_crashing(self, db):
        def _simulate_a_concurrent_caller_winning_the_race(*args, **kwargs):
            db.add(models.HealthExperiment(started_on=TODAY.isoformat(), text="Winner's experiment"))
            db.commit()
            raise IntegrityError("INSERT INTO health_experiments ...", {}, Exception("UNIQUE constraint failed"))

        with patch(
            "routers.correlations._generate_experiment",
            side_effect=_simulate_a_concurrent_caller_winning_the_race,
        ):
            exp = get_or_generate_active_experiment(db, TODAY, 0)

        assert exp is not None
        assert exp.text == "Winner's experiment"
        assert exp.status == "active"
