"""
SQLAlchemy models for the Quantum Task backend.

Date/time storage convention
─────────────────────────────
Three patterns are used, intentionally:

• ``DateTime`` columns holding a UTC instant (e.g. ``Card.created_at``,
  ``Card.completed_at``, ``Card.archived_at``, ``WithingsCredentials.last_synced``,
  ``HealthExperiment.created_at``/``dismissed_at``) — store Python ``datetime``
  objects from ``datetime.now(timezone.utc)``. SQLite strips tzinfo on save, so
  these come back out of the DB as *naive* datetimes; UTC is a convention, not
  something the column enforces. When serialising one of these for the API
  (e.g. in a response schema), re-attach ``tzinfo=timezone.utc`` before calling
  ``.isoformat()`` — a bare naive ISO string has no offset, so `new Date(...)`
  on the frontend parses it as local time and displays the wrong clock time.
  (This was a real bug for ``WithingsCredentials.last_synced`` — fixed by
  attaching tzinfo in the router rather than just here in a comment.)

• ``DateTime`` columns holding a naive *local* wall-clock time (e.g.
  ``Card.scheduled_at``, ``FoodEntry.consumed_at``, ``WorkoutEntry.logged_at``)
  — these represent something the user meant in their own timezone ("3pm
  today"), resolved from the request's local date via ``deps.local_date()``/
  the ``X-Local-Date`` header and stored as-is, with no UTC conversion. The
  frontend's bare `new Date(...)` parsing is correct for these *because* they
  hold local time already — do not "fix" them by attaching UTC tzinfo.

• ``String`` columns holding YYYY-MM-DD dates (e.g. ``HabitCompletion.date``,
  ``HabitStreakDay.date``, ``WithingsMeasurement.date``, ``HealthExperiment.started_on``)
  — store date-only
  values as plain strings.  SQLite has no native DATE type; using String avoids
  timezone ambiguity for calendar dates that are inherently tz-agnostic (a
  habit "completed on 2026-06-20" is the same regardless of tz).

New models should follow the same convention — and be deliberate about which
of the first two patterns a new timestamp column follows, since they require
opposite handling at the API boundary:
  - UTC instant: use ``datetime.now(timezone.utc)``; attach tzinfo when serialising.
  - Local wall-clock time: resolve from the request's local date; serialise as-is.
  - Use ``String`` (YYYY-MM-DD) for calendar date keys with no time component.
"""
from sqlalchemy import Column, Integer, String, Boolean, DateTime, Float, Text, Table, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from datetime import datetime, timezone
from database import Base


card_tags = Table(
    "card_tags",
    Base.metadata,
    Column("card_id", Integer, ForeignKey("cards.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
)


class Tag(Base):
    __tablename__ = "tags"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, unique=True)
    color = Column(String, nullable=False, default="#6b7280")
    is_project = Column(Boolean, nullable=False, default=False)


class Card(Base):
    __tablename__ = "cards"

    id = Column(Integer, primary_key=True, index=True)
    # title: headline shown everywhere — required for all cards
    title = Column(String, nullable=False)
    # description: optional text content — short context shown in the detail modal
    #   set by the LLM parser or manually in the add/edit modals
    description = Column(String, nullable=True)
    # section: which board column the card belongs to — today | week | month | later
    section = Column(String, nullable=False, default="today")
    scheduled_at = Column(DateTime, nullable=True)
    completed = Column(Boolean, default=False)
    completed_at = Column(DateTime, nullable=True)
    position = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    # raw_input: verbatim text the user typed into Quick Add — kept for debugging LLM parsing
    raw_input = Column(String, nullable=True)
    recurrence_rule = Column(String, nullable=True)  # daily | weekly | monthly | yearly
    external_id = Column(String, nullable=True, index=True)  # e.g. "github:owner/repo/issues/123"
    body = Column(String, nullable=True)  # legacy column — not used in new code, kept to avoid migration
    spec = Column(Text, nullable=True)    # AI-synthesized implementation spec (markdown)
    updated_at = Column(DateTime, nullable=True)
    archived = Column(Boolean, default=False)
    archived_at = Column(DateTime, nullable=True)
    snoozed_until = Column(String, nullable=True)   # YYYY-MM-DD — suppress from insights until this date
    waiting_reason = Column(String, nullable=True)  # free-text context shown as a badge on the board
    today_since = Column(DateTime, nullable=True)   # when card last entered the 'today' section
    tags   = relationship("Tag", secondary="card_tags", lazy="joined")
    # cascade="all, delete-orphan": CardThread.card_id is NOT NULL, so without this SQLAlchemy's
    # default relationship behavior (nullify the child's FK when the parent is deleted) violates
    # that constraint -- deleting any card with a thread raised IntegrityError unconditionally
    # until this was added. Matches the FK's own ondelete="CASCADE" (see CardThread.card_id).
    thread = relationship("CardThread", uselist=False, back_populates="card", lazy="joined",
                           cascade="all, delete-orphan")

    @property
    def thread_output(self):
        return self.thread.output if self.thread else None


class CardThread(Base):
    """Persistent multi-turn assistant conversation attached to a card."""
    __tablename__ = "card_threads"

    id         = Column(Integer, primary_key=True, index=True)
    card_id    = Column(Integer, ForeignKey("cards.id", ondelete="CASCADE"), nullable=False, unique=True)
    card       = relationship("Card", back_populates="thread")
    # context: the user-pasted document/email/etc. that persists across turns
    context    = Column(Text, nullable=True)
    # messages: JSON array of {role, content, ts} — the chat history
    messages   = Column(Text, nullable=False, default="[]")
    # output: user-saved result text, shown in the card detail view
    output     = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, nullable=True)


class CalendarMapping(Base):
    __tablename__ = "calendar_mappings"

    id = Column(Integer, primary_key=True, index=True)
    tag_id = Column(Integer, ForeignKey("tags.id", ondelete="CASCADE"), nullable=False)
    ical_url = Column(String, nullable=False)
    name = Column(String, nullable=False, default="")


class EventDiscoveryFeed(Base):
    """Public iCal feeds used for event discovery (not personal calendars)."""
    __tablename__ = "event_discovery_feeds"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, default="")
    ical_url = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    # iCal fetch cache — refreshed every ~3 hours
    last_fetched = Column(DateTime, nullable=True)   # naive UTC
    cached_events = Column(Text, nullable=True)       # JSON-serialized event list


class DiscoveryFeedback(Base):
    """User thumbs-up / thumbs-down on discovered events, used to train the LLM ranker."""
    __tablename__ = "discovery_feedback"

    id = Column(Integer, primary_key=True, index=True)
    event_uid = Column(String, nullable=False, unique=True, index=True)
    event_title = Column(String, nullable=False)
    event_description = Column(String, nullable=True)
    interested = Column(Boolean, nullable=False)  # True = liked, False = not interested
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Trip(Base):
    """A travel window that pauses habit-streak accounting without pausing logging.

    start_date/end_date are "YYYY-MM-DD" local-wall-clock date strings, matching
    HabitCompletion.date/HabitStreakDay.date's convention (see streak.py). end_date is
    null while the trip is still active -- open-ended by design, closed explicitly via
    POST /api/trip/{id}/end rather than requiring a guessed return date up front."""
    __tablename__ = "trips"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=True)
    start_date = Column(String, nullable=False)
    end_date = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    retrospective_sent = Column(Boolean, default=False)
    # True when the trip ended too soon after it started (see trip/router.py's
    # MIN_TRIP_DURATION_MINUTES) to be a real trip rather than an accidental toggle --
    # distinct from retrospective_sent=False, which means "still owed, retry" and would
    # otherwise make the scheduler backstop send a retrospective for a trip that never happened.
    retrospective_skipped = Column(Boolean, default=False)


class DiscoveryRankingCache(Base):
    """Persisted LLM event-ranking results, keyed by a hash of (interests + feedback +
    event ids) -- survives a Cloud Run cold start instead of forcing a full re-rank on
    nearly every open, since the app runs min-instances=0 and the in-memory ranking cache
    doesn't. See DISCOVERY_IMPROVEMENTS.md Phase 5."""
    __tablename__ = "discovery_ranking_cache"

    id = Column(Integer, primary_key=True, index=True)
    rkey = Column(String, nullable=False, unique=True, index=True)
    results_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


habit_tags = Table(
    "habit_tags",
    Base.metadata,
    Column("habit_id", Integer, ForeignKey("habits.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
)


class Habit(Base):
    __tablename__ = "habits"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    archived = Column(Boolean, default=False)
    archived_at = Column(DateTime, nullable=True)
    health_metric = Column(String, nullable=True)   # 'steps' | 'fat_ratio' | None
    health_goal = Column(Float, nullable=True)       # target value (steps count or % body fat)
    food_avoid_name = Column(String, nullable=True)   # set when auto-tracking a food-elimination
                                                        # experiment (see correlations.py's
                                                        # check_food_avoidance_habits) -- exact
                                                        # same lowercased name as the linked
                                                        # HealthExperiment.food_name
    food_avoid_target = Column(Float, nullable=True)  # target occurrences/week, 0 = eliminate entirely
    food_increase_name = Column(String, nullable=True)   # set when auto-tracking a food-increase
                                                           # experiment (see correlations.py's
                                                           # check_habit_for_food) -- exact same
                                                           # lowercased name as the linked
                                                           # HealthExperiment.food_increase_name
    food_increase_target = Column(Float, nullable=True)  # target quantity PER DAY (not per
                                                           # week) -- check_habit_for_food
                                                           # checks this habit off for a day
                                                           # only once that many matching
                                                           # FoodEntry rows are logged that day
    tags = relationship("Tag", secondary="habit_tags", lazy="joined")


class HabitCompletion(Base):
    __tablename__ = "habit_completions"
    __table_args__ = (UniqueConstraint("habit_id", "date"),)

    id = Column(Integer, primary_key=True, index=True)
    habit_id = Column(Integer, ForeignKey("habits.id", ondelete="CASCADE"), nullable=False)
    date = Column(String, nullable=False)  # YYYY-MM-DD


class HabitStreakDay(Base):
    """Materialised streak counts — one row per (habit, completed date).
    Only completed days are stored; absence == not completed that day.
    streak = number of consecutive completed days up to and including this date.
    """
    __tablename__ = "habit_streak_days"

    habit_id = Column(Integer, ForeignKey("habits.id", ondelete="CASCADE"), primary_key=True)
    date     = Column(String, primary_key=True)   # YYYY-MM-DD
    streak   = Column(Integer, nullable=False)


class WorkoutEntry(Base):
    """One logged workout session."""
    __tablename__ = "workout_entries"

    id          = Column(Integer, primary_key=True, index=True)
    raw_input   = Column(String, nullable=False)   # original text from user
    type        = Column(String, nullable=False)   # normalized: run|cycle|row|swim|strength|yoga|sport|wellness|mental|other
    value       = Column(Float,  nullable=True)    # e.g. 5000 (distance), 185 (weight), 45 (minutes)
    unit        = Column(String, nullable=True)    # e.g. "m", "lbs", "min" — display only, not interpreted
    notes       = Column(String, nullable=True)    # brief LLM note
    logged_at   = Column(DateTime, nullable=False) # when the workout happened
    created_at  = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class FoodEntry(Base):
    """One logged food or drink item."""
    __tablename__ = "food_entries"

    id          = Column(Integer, primary_key=True, index=True)
    raw_input   = Column(String, nullable=False)          # original text from user
    name        = Column(String, nullable=False)           # parsed name ("donut", "coffee with milk")
    category    = Column(String, nullable=False)           # "food" | "drink"
    consumed_at = Column(DateTime, nullable=False)         # when eaten/drunk (defaults to now)
    notes       = Column(String, nullable=True)            # brief LLM nutritional assessment
    quality     = Column(Integer, nullable=True)           # 1–10 (10 = highly nutritious)
    calories    = Column(Integer, nullable=True)           # estimated kcal
    sodium_mg   = Column(Integer, nullable=True)           # estimated milligrams of sodium
    created_at  = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class HealthExperiment(Base):
    """One row per experiment — persisted for historical comparison."""
    __tablename__ = "health_experiments"

    id         = Column(Integer, primary_key=True, index=True)
    # Local calendar date the experiment began, "YYYY-MM-DD" -- a rolling anchor, not tied
    # to any ISO calendar week (replaces the old `week` column). A plain local-date string
    # like HabitCompletion.date, set once at creation from the caller's already-correct
    # local `today` -- never re-derived from created_at (a UTC instant) at read time, the
    # exact bug class this app's timezone-handling convention exists to avoid.
    started_on    = Column(String, nullable=False)
    # Length of this experiment's active window in days. Always 7 today, but a real
    # per-row field (not a module constant) so a future variable-duration experiment
    # (shorter, every-other-day, etc.) needs no schema change.
    duration_days = Column(Integer, nullable=False, default=7)
    text       = Column(String, nullable=False)        # LLM description shown to user
    hypothesis = Column(String, nullable=True)
    action     = Column(String, nullable=True)         # specific daily action
    habit_id         = Column(Integer, nullable=True)  # linked 🧪 habit (no FK — habit may be archived)
    health_metric    = Column(String, nullable=True)
    health_goal      = Column(Float, nullable=True)
    routine_type     = Column(String, nullable=True)   # raw LLM "workout"|"habit"|"food"|None,
                                                         # persisted as-given for post-hoc debugging
                                                         # of generation drift (independent of which
                                                         # field-group actually ends up populated)
    created_at  = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    dismissed_at = Column(DateTime, nullable=True)  # when this experiment stopped being
                                                     # active -- dismissed OR skipped
    status      = Column(String, default="active")    # "active" | "dismissed" | "skipped"
                                                        # (skipped = ended with no outcome
                                                        # recorded; never shows in history or
                                                        # the routine leaderboard)

    # Outcome metrics — filled on dismiss
    habit_completion_rate = Column(Float, nullable=True)  # 0–1 fraction of days checked
    weight_delta    = Column(Float, nullable=True)   # kg/day during the experiment window
    fat_delta       = Column(Float, nullable=True)   # %/day during the experiment window
    weight_baseline = Column(Float, nullable=True)   # avg kg/day across prior weeks (control)
    fat_baseline    = Column(Float, nullable=True)

    # Workout-routine experiments (e.g. "row 2mi/day instead of 1mi") -- set at
    # generation time when the experiment targets an established WorkoutEntry
    # type rather than a Withings metric; outcome fields filled on dismiss.
    workout_type           = Column(String, nullable=True)   # WorkoutEntry.type, e.g. "row"
    workout_target_value   = Column(Float, nullable=True)
    workout_unit           = Column(String, nullable=True)
    workout_baseline_avg   = Column(Float, nullable=True)
    workout_experiment_avg = Column(Float, nullable=True)
    workout_baseline_n     = Column(Integer, nullable=True)
    workout_experiment_n   = Column(Integer, nullable=True)
    workout_p              = Column(Float, nullable=True)

    # Matched weight/fat baseline, same concept as food_baseline_weeks_n below
    # -- weeks this workout type was actually being logged, not an unmatched
    # average of all 90 days. Falls back to the generic all-other-weeks
    # baseline (workout_baseline_weeks_n stays null) when fewer than 2 such
    # weeks exist. The confound check itself lives in `confounds` below, not
    # here -- it's the same check regardless of experiment type.
    workout_baseline_weeks_n       = Column(Integer, nullable=True)

    # Food-elimination/reduction experiments (e.g. "cut out coffee this
    # week") -- set at generation time when the experiment targets a
    # regularly-eaten FoodEntry.name rather than a Withings metric or
    # workout/habit routine. No t-test outcome (unlike workout_p) -- adherence
    # is a plain count, not a significance test. weight_delta/fat_delta above
    # are still the outcome signal, but weight_baseline/fat_baseline get
    # overridden at outcome time to the mean across weeks this food was
    # ACTUALLY present (food_baseline_weeks_n of them) rather than every
    # other week regardless of relevance -- falls back to the generic
    # all-other-weeks baseline (food_baseline_weeks_n stays null) when fewer
    # than 2 such weeks exist in the data.
    food_name               = Column(String, nullable=True)   # matched FoodEntry.name, lowercased
    food_baseline_frequency = Column(Float, nullable=True)    # established occurrences/week before
    food_target_frequency   = Column(Float, nullable=True)    # target during the experiment week (0 = eliminate)
    food_experiment_count   = Column(Integer, nullable=True)  # actual occurrences logged during the week
    food_baseline_weeks_n   = Column(Integer, nullable=True)  # weeks the food-specific baseline was averaged over

    # Food-increase experiments (e.g. "eat 2 protein bars every day") -- the
    # positive-presence mirror of food_name/food_target_frequency above. Deliberately a
    # separate field pair rather than reusing food_name/food_target_frequency: the
    # reduction fields' outcome/verdict logic (see food_experiment_count <=
    # food_baseline_frequency / 2 in _experiment_succeeded) is reduction-direction only,
    # and would silently misjudge an increase target if it shared the same columns. An
    # increase experiment has no baseline to speak of (often a food not regularly eaten
    # at all), so it's scored via the generic habit_completion_rate path instead, same as
    # a plain routine_type="habit" experiment.
    food_increase_name   = Column(String, nullable=True)   # matched FoodEntry.name, lowercased
    food_increase_target = Column(Float, nullable=True)    # target quantity PER DAY (1-10),
                                                             # not a weekly total -- see
                                                             # correlations.check_habit_for_food

    # Confound check, computed for EVERY experiment type (food/workout/habit alike) at
    # outcome time -- JSON dict of {variable: {"baseline": x, "experiment": y}}, currently
    # avg_calories and avg_steps (see _confound_summary in correlations.py). Baseline weeks
    # are the food/workout-matched present-weeks when available, else the same generic
    # all-other-weeks set used for weight_baseline/fat_baseline above -- which is the only
    # option a habit experiment ever has, since its tracking habit is always freshly created
    # for that one week and has no prior history of its own to match against. A full
    # multivariate/confound-adjusted model isn't supportable with the ~12-13 weeks of paired
    # data this app typically has (see PRODUCT_NOTES.md) -- this is the cheap, honest middle
    # step: surface the most obvious rival explanations rather than silently crediting
    # whatever the experiment was actually about. Only present when there's data to compute
    # it; missing/None otherwise, same as everything else here.
    confounds = Column(Text, nullable=True)


class WithingsMeasurement(Base):
    """One row per (date, metric) — upserted on each sync."""
    __tablename__ = "withings_measurements"
    __table_args__ = (UniqueConstraint("date", "metric", name="uq_withings_date_metric"),)

    id = Column(Integer, primary_key=True, index=True)
    date = Column(String, nullable=False)    # YYYY-MM-DD
    metric = Column(String, nullable=False)  # 'steps' | 'fat_ratio'
    value = Column(Float, nullable=False)
    synced_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    source = Column(String, nullable=False, default="withings")  # 'withings' | 'manual'



class WithingsCredentials(Base):
    """Single-row table for Withings OAuth credentials.

    Replaces the JSON blob previously stored in AppSetting under key
    ``withings_credentials``.  ``last_synced`` replaces the old
    ``withings_last_synced`` AppSetting key.
    """
    __tablename__ = "withings_credentials"

    id              = Column(Integer, primary_key=True)
    access_token    = Column(String, nullable=False)
    token_type      = Column(String, nullable=False, default="Bearer")
    refresh_token   = Column(String, nullable=False)
    userid          = Column(Integer, nullable=False)
    client_id       = Column(String, nullable=False)
    consumer_secret = Column(String, nullable=False)
    expires_in      = Column(Integer, nullable=False, default=10800)
    last_synced     = Column(DateTime, nullable=True)


class PushSubscription(Base):
    """Web Push subscription for a browser/device."""
    __tablename__ = "push_subscriptions"

    id         = Column(Integer, primary_key=True, index=True)
    endpoint   = Column(String, nullable=False, unique=True)
    keys_auth  = Column(String, nullable=False)
    keys_p256dh = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class MoodLog(Base):
    """One energy/mood entry per calendar day."""
    __tablename__ = "mood_logs"

    id         = Column(Integer, primary_key=True)
    date       = Column(String,   nullable=False, unique=True)  # YYYY-MM-DD
    energy     = Column(Integer,  nullable=False)               # 1–5
    note       = Column(String,   nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, nullable=True)


class AppSetting(Base):
    """Generic key-value store for app-wide settings (e.g. export token)."""
    __tablename__ = "app_settings"

    key   = Column(String, primary_key=True)
    value = Column(String, nullable=False)


class LoginAttempt(Base):
    """Per-client-IP login failure tracking (see routers/auth.py's _client_ip). Keyed by IP
    rather than a single global counter -- a single shared counter meant anyone who found
    this app's public URL could lock the real owner out just by sending 5 wrong passwords,
    repeatedly. Rows are deleted on a successful login from that IP, so this table only ever
    holds IPs currently mid-lockout or with recent failures, not a permanent record."""
    __tablename__ = "login_attempts"

    ip              = Column(String, primary_key=True)
    failed_attempts = Column(Integer, nullable=False, default=0)
    lockout_until   = Column(String, nullable=True)  # ISO datetime string, or None


class CardEmbedding(Base):
    """Semantic embedding vector for a card, used for natural-language search."""
    __tablename__ = "card_embeddings"

    card_id    = Column(Integer, ForeignKey("cards.id", ondelete="CASCADE"), primary_key=True)
    embedding  = Column(Text, nullable=False)   # JSON array of floats
    updated_at = Column(DateTime, nullable=False)


class EngineeringItemEmbedding(Base):
    """Semantic embedding vector for a GitHub engineering item."""
    __tablename__ = "engineering_item_embeddings"

    item_id    = Column(Integer, ForeignKey("engineering_items.id", ondelete="CASCADE"), primary_key=True)
    embedding  = Column(Text, nullable=False)   # JSON array of floats
    updated_at = Column(DateTime, nullable=False)


class EngineeringItem(Base):
    """Read-only mirror of GitHub issues / PRs assigned to the user."""
    __tablename__ = "engineering_items"

    id          = Column(Integer, primary_key=True, index=True)
    external_id = Column(String, nullable=False, unique=True, index=True)
    title       = Column(String, nullable=False)
    item_type   = Column(String, nullable=False)   # "pr" | "issue"
    repo        = Column(String, nullable=False)   # "owner/repo"
    number      = Column(Integer, nullable=False)
    url         = Column(String, nullable=False)
    state          = Column(String, nullable=False, default="open")  # "open" | "closed"
    project_name   = Column(String, nullable=True)
    project_status = Column(String, nullable=True)
    synced_at      = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    body           = Column(Text, nullable=True)
    body_updated_at = Column(DateTime, nullable=True)

    comments = relationship("EngineeringItemComment", back_populates="item",
                            cascade="all, delete-orphan", order_by="EngineeringItemComment.created_at")


class EngineeringItemComment(Base):
    """A GitHub issue comment or PR review comment synced from the GitHub API.

    github_id stays column-level unique=True even though issue comments and PR review
    comments are technically independent GitHub ID sequences -- a real collision across the
    two would be a near-zero-probability event given GitHub's ID space, and if it ever did
    happen this constraint fails loudly (an IntegrityError on sync) rather than silently
    corrupting data, which is an acceptable tradeoff against the real complexity of migrating
    a composite unique constraint on SQLite. All lookups are scoped by (github_id,
    comment_type) at the application level regardless (see github_sync.py's
    _upsert_and_prune_comments), so this is belt-and-suspenders, not the only safeguard.
    """
    __tablename__ = "engineering_item_comments"

    id         = Column(Integer, primary_key=True, index=True)
    item_id    = Column(Integer, ForeignKey("engineering_items.id", ondelete="CASCADE"), nullable=False, index=True)
    github_id  = Column(Integer, nullable=False, unique=True)
    author     = Column(String, nullable=True)
    body       = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    # 'issue_comment' | 'pr_review_comment'. The latter carries a diff position (below) the
    # former never has, and is fetched from a different GitHub API than issue comments --
    # see github_sync.py's _sync_comments.
    comment_type = Column(String, nullable=False, default="issue_comment")
    diff_path    = Column(String, nullable=True)   # file path; pr_review_comment only
    diff_line    = Column(Integer, nullable=True)  # line number; pr_review_comment only
    # A user-local "I've seen/handled this, stop showing it" flag -- purely local state,
    # never synced to or affected by GitHub. github_sync.py's upsert only ever updates
    # author/body/updated_at/diff_path/diff_line on an existing row, never these two, so
    # re-syncing an already-dismissed comment (unchanged or edited on GitHub) never
    # un-dismisses it.
    dismissed    = Column(Boolean, nullable=False, default=False)
    dismissed_at = Column(DateTime, nullable=True)

    item = relationship("EngineeringItem", back_populates="comments")


class BridgeJob(Base):
    """A queued Claude Code bridge job — picked up by the local qtask-bridge agent."""
    __tablename__ = "bridge_jobs"

    id              = Column(Integer, primary_key=True, index=True)
    card_id         = Column(Integer, ForeignKey("cards.id", ondelete="CASCADE"), nullable=False)
    status          = Column(String, nullable=False, default="pending")  # pending|running|done|error|stalled|blocked|needs_confirmation
    target_repo     = Column(String, nullable=True)   # "owner/repo" — null means any bridge can claim
    branch_name     = Column(String, nullable=True)   # local branch created by bridge, e.g. qtask/42-fix-login
    agent_name      = Column(String, nullable=True)   # hostname of the machine that ran the job
    worktree_path   = Column(String, nullable=True)   # local filesystem path to the job's git worktree
    spec_snapshot   = Column(Text, nullable=True)
    prompt_snapshot = Column(Text, nullable=True)
    result          = Column(Text, nullable=True)
    output          = Column(Text, nullable=True)   # rolling last ~200 lines of Claude Code stdout
    created_at      = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at      = Column(DateTime, nullable=True)
    # Set for a "fix" job (CodeRabbit/review-comment feedback, fix_comment_ids also set) or a
    # "resume" job (continuing after an interrupted session, fix_comment_ids left unset) --
    # points at the original job whose branch_name/worktree_path this one resumes rather than
    # creating fresh, per agent_core.py's run_job(). SET NULL (not CASCADE): deleting the
    # original job shouldn't cascade-delete a resume/fix job that already ran against it.
    # Named resumes_job_id (not fix_of_job_id) since renaming: covers both cases, not just
    # "fix" -- see migration 00043's docstring for why this got renamed after the fact.
    resumes_job_id  = Column(Integer, ForeignKey("bridge_jobs.id", ondelete="SET NULL"), nullable=True)
    fix_comment_ids = Column(Text, nullable=True)  # JSON list of EngineeringItemComment.id, fix jobs only
    # User-supplied override for the branch name the bridge would otherwise auto-generate
    # (qtask/<card_id>-<slug>) -- set at queue time from the Code tab, read by
    # _create_worktree via next/pending's payload. branch_name (above) stays "what the
    # bridge actually reports back via /start" -- intent and fact don't collide in one
    # column. Null means "use the auto-generated default," same as before this existed.
    requested_branch_name = Column(String, nullable=True)
    # Set for a companion job that targets a DIFFERENT repo than the card's own GitHub link,
    # queued to run only after another job (in a different repo) finishes -- see
    # BRIDGE_CROSS_REPO_JOBS.md. Distinct from resumes_job_id above: that's same-repo
    # continuation of one job; this is cross-repo sequencing between two independent jobs. A
    # job with this set starts in "blocked" status (not "pending") and is unblocked by a
    # scheduler tick once the referenced job reaches "done" -- see telegram/scheduler.py.
    # SET NULL, not CASCADE: deleting the upstream job shouldn't cascade-delete a downstream
    # job that's already unblocked/run.
    depends_on_job_id = Column(Integer, ForeignKey("bridge_jobs.id", ondelete="SET NULL"), nullable=True)
    # `git diff --stat` (file names + line counts, not the actual code) against the primary
    # branch, captured client-side by the bridge CLI at completion time -- no GitHub PR or push
    # required, just the worktree's own base ref. Kept separate from `result` (a short
    # human-readable note, unchanged by this) so a single-repo job's Code tab/Telegram display
    # doesn't get noisier for everyone; only pulled in by bridge/unblock.py when building a
    # cross-repo companion job's prompt. See BRIDGE_CROSS_REPO_JOBS.md Phase 4.
    diff_summary = Column(Text, nullable=True)
    # JSON list of changed paths that matched a configured checkpoint pattern (see
    # app_setting_keys.CHECKPOINT_PATTERNS) -- set only when status == "needs_confirmation".
    # Null for every other status, including a job that finished clean with no match.
    checkpoint_matched_paths = Column(Text, nullable=True)
    # True when the automatic self-review pass (config.toml's self_review, mirroring
    # test_cmd/verify_acceptance's opt-in plumbing -- see agent_core.py's _run_self_review /
    # _parse_review_verdict) is why status == "needs_confirmation": the diff came back
    # ISSUES_FOUND, or the verdict was missing/unparseable (fails open). Deliberately a
    # separate column from checkpoint_matched_paths, not folded into it -- a job can be
    # flagged by one trigger, the other, or both, and merging them would lose "why." Null for
    # every other status, including a job that finished clean with self_review enabled.
    self_review_flagged = Column(Boolean, nullable=True)
    # Bridge-managed preview server (config.toml's auto_preview) -- independent of `status`
    # above: a job can be "done" while its preview process keeps running afterward.
    # preview_status: starting|running|failed|stopped, or null if auto_preview never ran for
    # this job. See agent_core.py's _start_preview/_report_preview_when_ready/
    # _kill_preview_if_running.
    preview_status = Column(String, nullable=True)
    preview_url = Column(Text, nullable=True)
    # Base64-encoded PNG screenshot of the confirmed-running auto_preview (config.toml's
    # visual_verify), captured by agent_core.py's _capture_preview_screenshot right after
    # _report_preview_when_ready confirms the preview is up. Stored inline as base64 text
    # (not object storage) -- this app already replicates its whole SQLite DB via litestream,
    # so no new infra is needed either way, and this is a single-user tool where the row-bloat
    # tradeoff (roughly hundreds of KB of base64 text per screenshot) isn't worth avoiding with
    # more infrastructure. Revisit only if that tradeoff ever actually matters. Null when
    # visual_verify never ran for this job.
    screenshot_data = Column(Text, nullable=True)
    # For a cross-repo companion job (depends_on_job_id set): the upstream job's preview_url,
    # IF it was already "running" at the exact moment this job was claimed via GET
    # /api/bridge/jobs/next/pending -- null otherwise (no dependency, upstream had no
    # auto_preview, or its preview hadn't come up yet). Checked fresh at claim time, not at
    # unblock time -- the upstream's auto_preview doesn't even attempt to start until after
    # its own /complete call returns, the same request that triggers the unblock, so checking
    # any earlier would almost always find nothing yet. Set alongside (not instead of) a short
    # note appended into prompt_snapshot itself, so the coding agent is actually told about
    # it -- this column exists so the Code tab can show "used a live preview" as its own UI
    # signal, the same pattern checkpoint_matched_paths/self_review_flagged already use,
    # instead of making a human re-read prompt text to find out. See
    # bridge/router.py's get_next_pending.
    live_preview_url_used = Column(Text, nullable=True)

    card = relationship("Card")


class BriefingCache(Base):
    """One row per section ('today' or 'week'), keyed on section+content hash.

    The primary key is '{section}:{content_hash}' so db.merge() works cleanly.
    """
    __tablename__ = "briefing_cache"

    id           = Column(String, primary_key=True)  # f"{section}:{content_hash}"
    section      = Column(String, nullable=False)     # "today" | "week"
    content_hash = Column(String, nullable=False)
    text         = Column(String, nullable=False)
    weather_json = Column(String, nullable=True)      # only populated for section="today"
    created_at   = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
