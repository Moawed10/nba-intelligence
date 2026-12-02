# Data Synchronization & Prediction Freshness

How NBA Intelligence keeps schedules, results, box scores and predictions current without manual refreshes, and without breaking prediction immutability ([ADR 0003](decisions/0003-immutable-predictions.md)).

**Implementation status:**
- Implemented and tested in Phase 3: scheduler, jobs, lifecycle, outbox, finalization, freshness service and corrections (`backend/app/sync/`, `backend/app/ingestion/`).
- Phase 4 added `GET /api/v1/data-status` and `meta.data_freshness` on every data response.
- Phase 7 adds prediction freshness, refresh and the evaluation handlers.

Evidence is in [test-report.md](test-report.md), and status in [implementation-status.md](implementation-status.md).

## Components

```mermaid
flowchart LR
    SCH[Scheduler loop<br/>app.cli sync-worker] -->|due jobs| LOCK{pg_try_advisory_lock<br/>per job key}
    LOCK -->|acquired| JOB[Job runner<br/>retry · backoff · lease heartbeat]
    LOCK -->|held elsewhere| SKIP[skip, no-op]
    JOB --> NBA[(nba_api)]
    JOB --> DB[(PostgreSQL)]
    JOB -->|emits| EV[(sync_events outbox)]
    EV --> HND[Event handlers<br/>same worker]
    HND --> DB
    HND --> PRED[Prediction freshness service]
    PRED --> DB
    API[FastAPI] -->|reads freshness| DB
```

- **One worker process** (`python -m app.cli sync-worker`) runs the scheduler loop and event handlers. It runs separately from the API, so web replicas never poll the NBA.
- **Two job lanes.** Bulk backfills (`careers`, `matchups`, `attendance`, `corrections`, `fan_posts`) run on their own thread with their own stats client; schedule, game logs, injuries, metadata and forecasts run on the main loop. Before 2026-11-29 everything shared one loop, and a careers refresh slowed by stats.nba.com retries (about 2 hours per 200 players) left forecasts and schedule polling waiting for hours, including during live games.
- **No broker.** Events are rows in `sync_events`, an outbox the worker drains in order. Kafka or RabbitMQ would add an always-on service for a few hundred events a day.
- **Multi-instance safety.** Before running, each job takes a PostgreSQL session advisory lock keyed by a hash of its job key. A second worker (accidental double deploy, overlapping restart) skips that job. In-memory locks are not relied on.
- **Restart recovery.** `sync_schedules.next_run_at` is persisted. A restarted worker runs anything overdue once (no backlog replay), and marks `running` runs whose lease heartbeat is older than 2 minutes as `abandoned` before retrying them.

## Schedule (configurable defaults)

Times are UTC internally. The NBA "game day" is computed in `America/New_York`, which covers DST transitions.

Implemented jobs (`app/sync/worker.py` `JOBS`):

| Job key | Idle interval | Active interval | Active when | Source |
|---|---|---|---|---|
| `schedule` | 30 min | 60 s | Some game is within 15 min of tip-off or later and not final (30 h cap) | `ScheduleLeagueV2`: game status (scheduled, in progress, final, postponed), and the score at the moment a game starts or ends |
| Live scores (own thread in the worker, not a scheduled job) | 30 s check | 5 s, doubling up to 60 s after failures | From 15 min before tip-off until final (6 h cap) | Each game's live box score from `cdn.nba.com` (nba_api's live `BoxScore`): score, status, clock and a snapshot of both teams' player lines. Games without one yet fall back to the `cdn.nba.com` scoreboard, then `ScoreboardV3`. Writes only games that changed, outside ingestion runs, so it does not advance `data_version` ([live scores](#live-scores)) |
| `game_logs` | 6 h | 10 min | A game is live, or a game from the last 36 h is final but its box score isn't confirmed stable | `LeagueGameLog` (team + player) for the current season's types |
| `metadata` | 24 h | — | Always | `LeagueStandingsV3`, `CommonAllPlayers`, `PlayerIndex` |
| `corrections` | 7 days | — | Always | Re-fetches the current season's game logs and logs any changed values |
| `careers` | 24 h | — | Waits while games are live | `PlayerCareerStats`, one request per active player with no stored career or a game stored since it was last written (`players_needing_careers`) |
| `matchups` | 3 h | — | Waits while games are live | `BoxScoreMatchupsV3`, one request per finished game with no rows yet ([who guarded whom](#who-guarded-whom)) |
| `attendance` | 6 h | — | Always | `BoxScoreSummaryV3`, one request per finished game with no attendance yet |
| `injuries` | 30 min | — | Always | ESPN injury report |
| `fan_posts` | 1 h | — | Only when Bluesky credentials are set | Bluesky post search |
| `predictions` | 15 min | — | Always | No outside source: scores finished games and refreshes stale forecasts for games in the next 48 h. It writes no NBA data and does not advance `data_version` |

Training stays a manual CLI step per [ADR 0002](decisions/0002-no-http-admin-operations.md); no job checks whether a retrain is due.

Scores during a game come from the live scores thread above; player stats enter `player_game_stats` only from the final box score. A box score counts as stable once a `game_logs` run leaves all of a game's player lines unchanged, which sets `stats_finalized_at` and emits `GAME_STATS_FINALIZED`. Games older than 36 hours are marked stable silently, so a historical backfill emits no events.

The worker sleeps when nothing is due. There is no off-season switch: every enabled job keeps its interval all year. These cadences are polling intervals, not provider freshness guarantees. The UI never says "real time."

**Injuries** sync every 30 minutes from ESPN's public, unofficial injury feed, because the NBA's official report has no expected return date. Each sync replaces the stored report, so a player no longer listed counts as recovered. A name is matched only when exactly one active player has it; anything else is rejected and counted. An empty report never wipes stored rows. Return dates are the source's rough estimates. The feed has no published contract and could change without notice, in which case the dataset goes stale and the site shows its last sync time.

**Attendance** comes from the league box-score summary, one request per game, every 6 hours for this season's final games that have none. Zero or missing is stored as unknown.

### Live scores

Both scoreboards fell behind play on 2026-11-16: `ScoreboardV3` and the `cdn.nba.com` scoreboard each held a game's score and clock for up to 8 minutes, and still listed games as not started after tip-off. Each game's own `cdn.nba.com` box score followed play within 15 to 20 seconds. So every 5 seconds the poll requests the box score of each game that has tipped off or is due within 15 minutes. Before tip-off the box score doesn't exist yet (HTTP 403); such games, and any whose request fails, are read from the `cdn.nba.com` scoreboard, or from `ScoreboardV3` for a day that scoreboard no longer covers. That is one request per game per poll.

The `cdn.nba.com` requests use their own session that keeps no cookies. stats.nba.com sets bot-check cookies (`ak_bmsc`, `bm_sv`) for all of `.nba.com`; on 2026-12-01, two days into a worker run, the shared session's cookies got every `cdn.nba.com` request refused with HTTP 403, so no game updated while a fresh request went through. A box score refused after a game's tip-off is logged as `live box score refused after tip-off`, since before tip-off that reply is expected and goes unlogged.

The stored status reads like `Q2 6:25`, with the feed's last-minute form (`Q2 :24.2`) rewritten as `Q2 0:24`. The feed stamps the clock at each play, so between stamps the page counts it down itself, but only after it has seen the clock move, and each new stamp resets it. During play a stamp comes every 5 to 12 seconds, so after 12 seconds without one the page shows the last stamp again and holds it: a timeout or free throws stop the clock there rather than on a time the game never reached. (Until 2026-12-01 it counted on for 20 seconds and then froze, so every stoppage left the ticker up to 20 seconds ahead.)

When a game's clock reads the same as at the previous poll, the poll also fetches that game's `cdn.nba.com` play-by-play, so a game in play costs no extra request. If the latest action happened at that same moment and is a timeout, a foul, a free throw with more to shoot, or a replay review, it is stored as `provider_status.stoppage` with the team, and the API returns it as `live_stoppage` while the game is live. Pages show it next to the clock ("Cavaliers timeout", "Foul on the 76ers") and hold the clock still instead of counting it down. Anything else (a rebound, a substitution) explains nothing, so no reason is shown.

The same box score reply is stored in `live_box_scores`, one snapshot per game replaced on every poll, for the game page's live box score. It never touches `player_game_stats`, which holds only the official box score once a game is final.

## Game lifecycle

`games.status`: `scheduled → delayed → in_progress → final`, with side exits `postponed` and `cancelled`. Each game also stores `provider_status` (raw `gameStatus` + `gameStatusText`), `status_observed_at` and `stats_finalized_at`.

| From | Allowed to | Note |
|---|---|---|
| scheduled | delayed, in_progress, postponed, cancelled, final | `final` directly when a game was missed between polls |
| delayed | in_progress, postponed, cancelled, scheduled, final | |
| in_progress | final, postponed | Suspended games are treated as postponed |
| postponed | scheduled (new `tipoff_at`), cancelled, in_progress, final | Same `game_id` when the provider reuses it |
| final | final | Never downgraded. A stale non-final response is ignored and logged |
| cancelled | none | Terminal |

Every transition emits an event. Illegal transitions are rejected, logged, and counted in the run's `rows_rejected`.

## Events

| Event | Emitted when | Handler effects (all idempotent) |
|---|---|---|
| `GAME_SCHEDULE_UPDATED` | A tip-off, teams or status changed | Mark affected pregame predictions; bump `data_version` |
| `GAME_STARTED` | → `in_progress` | Close pregame window: no new pregame predictions; freeze the final pregame prediction per player |
| `GAME_COMPLETED` | → `final` | Enqueue box-score ingestion for the game |
| `GAME_STATS_FINALIZED` | Box score stable across two fetches | Write `prediction_evaluations`; refresh `model_evaluations` live slice |
| `PLAYER_STATS_UPDATED` | New or changed player lines | Invalidate player caches; recheck freshness of that player's upcoming predictions |
| `HISTORICAL_DATA_CORRECTED` | Correction detected | Log in `source_corrections`; re-score evaluations; invalidate caches |
| `PREDICTION_STALE` | Freshness service detected change | Regenerate if inside the pregame window |
| `INGESTION_FAILED` | Run ended `failed` | Freshness becomes `stale` or `unavailable` once thresholds pass |

`sync_events` has a unique `dedupe_key` (e.g. `GAME_COMPLETED:0022600123`), so re-emitting an event is a no-op.

### Game finalization sequence

1. Upsert the game row (`final`, scores).
2. Ingest the box score in one transaction; validate.
3. Statistics are derived on read (`app/stats`), so nothing needs recomputing in storage.
4. Bump `data_version`, which invalidates cached aggregates.
5. Once `stats_finalized`, write `prediction_evaluations` for every pregame and backtest prediction of that game. Prediction rows are untouched.
6. Refresh the live-evaluation summary.
7. The frontend picks up changes through the new `data_version` (Next.js `revalidate` and TanStack Query `staleTime`); no push channel is needed.

## Freshness tracking

Per dataset: `schedule`, `live_scores`, `final_box_scores`, `player_game_logs`, `season_stats`, `team_stats`, `prediction_features`, `predictions`.

Derived from `ingestion_runs` (one row per execution) and exposed by `GET /api/v1/data-status` and `meta.data_freshness`:

| Field | Source |
|---|---|
| `last_successful_sync` | Latest `succeeded` run `finished_at` |
| `last_attempted_sync` | Latest run `started_at` |
| `source_updated_at` | Max provider timestamp seen, when the source gives one |
| `status` | `fresh` / `aging` / `stale` / `unavailable` |
| `last_error` | Sanitized message from the latest failed run (no stack traces) |
| `coverage` | Earliest and latest `game_date` stored |

Status thresholds are configurable per dataset (`FRESHNESS__<DATASET>__AGING`, `__STALE`). Defaults are twice and four times the job interval while the job's window is active. `unavailable` means the last 3 attempts failed and no success exists within the stale window.

## Prediction freshness

Predictions are never modified. Freshness is a derived state computed from the stored snapshot and current data:

| State | Meaning | Detection |
|---|---|---|
| `current` | Latest prediction for this player and game; inputs unchanged | Snapshot hash equals a freshly built snapshot |
| `stale` | Inputs changed or older than `PREDICTION_MAX_AGE` (default 12 h) | New completed games for the player or opponent, a feature change, or age |
| `invalid` | The matchup changed | Player changed teams, opponent changed, or game postponed or cancelled |
| `superseded` | A newer prediction exists | Another row has `supersedes_prediction_id` pointing at this one |
| `final_pregame` | Last pregame prediction made before tip-off | Latest `pregame` row with `created_at < tipoff_at`; used for evaluation |

Dependency-aware refresh: the freshness job only checks predictions for games in the next 48 h whose player, team or opponent appears in events since the prediction's `data_cutoff_at`, plus those past the age limit. When regeneration is needed and `now < tipoff_at`, a new row is inserted with `supersedes_prediction_id` set. After tip-off nothing is generated, and the API returns 409 `game_already_started`.

Automatic generation covers **only players someone has already requested** for that game. The system does not predict every player in the league ([api-contracts.md](api-contracts.md#prediction-contract)). An active-model change makes predictions `stale` but does not regenerate them automatically.

## Failure handling

| Class | Examples | Behavior |
|---|---|---|
| Retryable | Timeout, connection reset, 429, 5xx | Exponential backoff with full jitter (1 s base, 60 s cap, ≤ 5 attempts); `Retry-After` honored when present |
| Non-retryable | 4xx other than 429, schema mismatch, validation failure | Fail immediately; record the error; no retries |
| Partial | Fewer rows than already stored for completed games | Run fails without writing ([data-ownership.md](data-ownership.md#nba-data-provenance-and-reconciliation)) |
| DB outage | Connection refused mid-run | Transaction rolls back; run marked `failed` on the next connection; next schedule retries |
| Interrupted | Worker killed | Lease expires → `abandoned` → rerun; upserts make the rerun safe |

Each batch is one transaction. Previously committed data stays readable throughout, and the API serves it with its freshness status.

## Corrections

The weekly `corrections` job re-fetches final games from the last 30 days and compares normalized values column by column. Differences are written to `source_corrections`, the authoritative row is updated, and `HISTORICAL_DATA_CORRECTED` is emitted. Evaluation rows are re-scored; prediction rows and their feature snapshots are not touched.

## Monitoring

`ingestion_runs` records job key, status, start, finish, duration, `rows_fetched`, `rows_inserted`, `rows_updated`, `rows_rejected`, `retry_count`, `error`. `sync_schedules` records `next_run_at`. These are readable through the CLI (`app.cli sync-status`) and summarized publicly by `/data-status`, which shows freshness only: no hostnames, credentials or traces. There is no public control endpoint.

## Frontend indicators

`FreshnessBadge` and prediction labels map states to short text: "Updated 5 min ago", "Final", "Data temporarily unavailable · showing results through Oct 27", "Made before tip-off", "Newer prediction available". They are static text, with no toasts or animation.

## Tests (added with Phases 3 and 7)

All use recorded provider fixtures and simulated failures; CI never calls the live NBA API.

- Scheduler: due-job selection, active windows, sleep when idle
- Duplicate prevention: two workers, one advisory lock; the job runs once
- Retry: retryable vs non-retryable errors, backoff bounds, `Retry-After`, attempt cap
- Rollback: failure mid-batch leaves prior data unchanged
- Partial response rejected
- Lifecycle: every allowed and forbidden transition; no downgrade from `final`
- Corrections: detected, logged, evaluations re-scored, predictions untouched
- Prediction freshness: stale, invalid, superseded and final-pregame classification; no pregame rows after tip-off
- Cache invalidation on `data_version` bump
- Restart recovery: abandoned lease rerun; overdue jobs run once
- Time zones: game-day boundaries across the March and November DST changes

## Score forecast lifecycle

Score forecasts follow the same rules as player forecasts. Freshness is derived, not stored: `superseded`, `invalid` (postponed or cancelled), `final_pregame` (past tip-off), `stale` (inputs or serving release changed) or `current`. The `predictions` job refreshes stale forecasts for games in the next 48 hours and closes them at tip-off. Since 2026-11-27 it also stores a player forecast for every active player on both rosters of those games who has played this season or last, so live accuracy covers whole games rather than only the players someone looked up (before then, 5 players had forecasts from release 2026.11.14-1 in its first 13 days). Players short of the minimum games are skipped. `GAME_STATS_FINALIZED` scores both player and score forecasts. `HISTORICAL_DATA_CORRECTED` rescores player forecasts, and the `predictions` job rescores score forecasts when a game's final score no longer matches its evaluation.

## Who guarded whom

`player_matchups` holds the NBA's per-game tracking of which defender guarded which player (`boxscorematchupsv3`, one request per game, published some hours after the final). The `matchups` sync job fetches finished games of the current season every 3 hours.

**Backfill:** `python -m app.cli ingest matchups [--seasons 2025,2024] [--interval 10]`, newest games first. It is safe to stop and re-run, since it only asks for games with no rows yet. On 2026-11-03 a backfill at about one request per 3 seconds made stats.nba.com stop answering this connection after a few hundred requests, which also failed the schedule sync for two hours. So it now defaults to one request every 10 seconds, waits while games are live, keeps its work in short runs, and stops after two failed games in a row. Do not lower the interval without watching the schedule job.

The backfill was stopped on 2026-11-10 with 2021-22 onward stored (7,070 games, a handful the source has no table for) and 2018-19 to 2020-21 missing, because the features did not improve the model ([result](model-methodology.md#result-not-used)). The sync job still keeps the current season, which is what "Most often guarded by" uses.

## Fan posts

`fan_posts` holds each team's most relevant recent public Bluesky posts. The `fan_posts` job searches once an hour with the owner's app password (`NBA_BLUESKY_HANDLE`, `NBA_BLUESKY_APP_PASSWORD`; never committed, and the job does nothing without them). Only the worker contacts Bluesky; the API and the browser read stored rows. Implementation: `backend/app/ingestion/fan_posts.py`.

**Search:** the team's nickname and full name as phrases, past 7 days, English, Bluesky's "top" order. Nicknames that are everyday words or shared with other leagues (Heat, Magic, Kings and others) search the full name only.

**A post is kept only if it:** names the team as whole words, and if it uses only a nickname that is also an everyday thing (Cavaliers, Clippers, Mavericks, Nuggets, Pelicans, Raptors) the post is also about basketball: a game word, a record like 7-11, or another team; has at least 3 likes and 25 characters; isn't a reply or a quote, which make no sense without their context; isn't mostly numbers or an automated score line; and contains no profanity, betting or political terms from a short word list.

**Respecting authors:** a post is dropped if its author has any label, including `!no-unauthenticated` (the author's request not to be shown to logged-out viewers), or if the post has a moderation label. Each sync replaces the stored set, so a deleted post leaves within about an hour. Searches retry dropped connections three times with backoff and give up after 15 seconds of silence; a team whose search still fails keeps its previous posts while the other teams refresh, and the run fails only when every team's search does. Every post on the page shows its author and links to the original.

**Ranking:** `(likes + 2 x reposts + replies)`, halving every 3 days; one post per author; 8 stored per team, 5 shown.

**Limits, stated on the page:** this is what got engagement among posts mentioning a team, not a measure of fan opinion. Word lists are blunt, so an off-topic or unkind post can still appear. Sentiment is not analysed.
