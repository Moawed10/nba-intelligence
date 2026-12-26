"""The compact online copy: the project's own schema, with the three largest tables replaced by
smaller ones and views under the old names, so the API's queries run on it unchanged."""

STATS = ("pts", "reb", "ast", "fg3m", "stl", "blk", "min")

COMPACT_SCHEMA = f"""
DO $$
DECLARE r record;
BEGIN
    EXECUTE format('ALTER DATABASE %I SET timezone TO ''UTC''', current_database());
    FOR r IN SELECT conrelid::regclass AS tbl, conname FROM pg_constraint
             WHERE contype = 'f' AND connamespace = 'public'::regnamespace
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
    END LOOP;
END $$;

DROP TABLE player_matchups, prediction_evaluations, prediction_values, predictions,
    sync_schedules;

CREATE TABLE online_state (
    build_id uuid PRIMARY KEY,
    schema_revision text NOT NULL,
    pushed_at timestamptz,
    standby_since timestamptz,
    standby_at timestamptz
);
CREATE TABLE online_artifacts (path text PRIMARY KEY, data bytea NOT NULL);

CREATE TABLE online_matchup_games (game integer PRIMARY KEY);
CREATE TABLE online_matchups (
    off_player_id integer NOT NULL,
    def_player_id integer NOT NULL,
    game integer NOT NULL,
    possessions_x10 smallint NOT NULL,
    pts smallint NOT NULL,
    def_team_id integer NOT NULL,
    ast smallint NOT NULL,
    fg3m smallint NOT NULL
);
CREATE INDEX ix_online_matchups_game ON online_matchups (game);
CREATE INDEX ix_online_matchups_off ON online_matchups (off_player_id);
CREATE INDEX ix_online_matchups_def ON online_matchups (def_player_id, def_team_id);
CREATE VIEW player_matchups AS
SELECT ('00' || game::text)::varchar(10) AS game_id, off_player_id, def_player_id,
       def_team_id,
       (possessions_x10 / 10.0)::numeric(6, 2) AS partial_possessions, pts, ast, fg3m
FROM online_matchups;

CREATE TABLE online_forecasts (
    id uuid PRIMARY KEY,
    player_id integer NOT NULL,
    game_id varchar(10) NOT NULL,
    release_id uuid NOT NULL,
    kind prediction_kind NOT NULL,
    data_cutoff_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    double_double_probability float8,
    feature_snapshot jsonb,
    feature_snapshot_sha256 varchar(64),
    explanation jsonb,
    point float8[] NOT NULL,
    lower float8[] NOT NULL,
    upper float8[] NOT NULL,
    actual float8[],
    evaluated_at timestamptz
);
CREATE INDEX ix_online_forecasts_player ON online_forecasts (player_id, kind);
CREATE INDEX ix_online_forecasts_game ON online_forecasts (game_id);
CREATE INDEX ix_online_forecasts_release ON online_forecasts (release_id, kind);
CREATE VIEW predictions AS
SELECT f.id, f.player_id, f.game_id, f.release_id, f.kind,
       'ok'::prediction_status AS status, r.feature_schema_version,
       coalesce(f.feature_snapshot, '{{}}'::jsonb) AS feature_snapshot,
       coalesce(f.feature_snapshot_sha256, '')::varchar(64) AS feature_snapshot_sha256,
       f.explanation, f.data_cutoff_at, f.created_at,
       f.double_double_probability, NULL::uuid AS supersedes_prediction_id
FROM online_forecasts f JOIN model_releases r ON r.id = f.release_id;
CREATE VIEW prediction_values AS
SELECT f.id AS prediction_id, s.stat::predicted_stat AS stat, f.point[s.i] AS point,
       f.lower[s.i] AS lower, f.upper[s.i] AS upper, 0.80::numeric(3, 2) AS interval_level
FROM online_forecasts f
CROSS JOIN (VALUES {", ".join(f"('{s}', {i})" for i, s in enumerate(STATS, 1))}) AS s (stat, i);
CREATE VIEW prediction_evaluations AS
SELECT f.id AS prediction_id, s.stat::evaluated_stat AS stat, f.actual[s.i] AS actual,
       abs(CASE WHEN s.i = 8 THEN f.double_double_probability ELSE f.point[s.i] END
           - f.actual[s.i]) AS abs_error,
       CASE WHEN s.i < 8
            THEN f.lower[s.i] <= f.actual[s.i] AND f.actual[s.i] <= f.upper[s.i]
       END AS within_interval,
       f.evaluated_at
FROM online_forecasts f
CROSS JOIN (VALUES {", ".join(f"('{s}', {i})" for i, s in enumerate((*STATS, "double_double"), 1))})
    AS s (stat, i)
WHERE f.actual[s.i] IS NOT NULL;

CREATE FUNCTION online_add_forecast() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM online_forecasts WHERE id = NEW.supersedes_prediction_id;
    INSERT INTO online_forecasts (id, player_id, game_id, release_id, kind, data_cutoff_at,
        created_at, double_double_probability, feature_snapshot, feature_snapshot_sha256,
        explanation, point, lower, upper)
    VALUES (NEW.id, NEW.player_id, NEW.game_id, NEW.release_id, NEW.kind, NEW.data_cutoff_at,
        NEW.created_at, NEW.double_double_probability, NEW.feature_snapshot,
        NEW.feature_snapshot_sha256, NEW.explanation, array_fill(0::float8, ARRAY[7]),
        array_fill(0::float8, ARRAY[7]), array_fill(0::float8, ARRAY[7]));
    RETURN NEW;
END $$;
CREATE TRIGGER add_forecast INSTEAD OF INSERT ON predictions
    FOR EACH ROW EXECUTE FUNCTION online_add_forecast();

CREATE FUNCTION online_add_value() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE i integer := array_position(enum_range(NULL::predicted_stat), NEW.stat);
BEGIN
    UPDATE online_forecasts SET point[i] = NEW.point, lower[i] = NEW.lower, upper[i] = NEW.upper
    WHERE id = NEW.prediction_id;
    RETURN NEW;
END $$;
CREATE TRIGGER add_value INSTEAD OF INSERT ON prediction_values
    FOR EACH ROW EXECUTE FUNCTION online_add_value();
"""
