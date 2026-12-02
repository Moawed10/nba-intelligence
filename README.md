# NBA Intelligence

**Forecasts for every NBA player's next game, built on real box scores and checked against what actually happens.**

Pick a player and an upcoming game, and the site predicts his points, rebounds, assists, threes, steals, blocks and minutes, each with a likely range, plus the chance of a double-double. It also predicts final scores and win chances for every upcoming game, explains in plain words what each forecast draws on, and scores every forecast against the real result once the game ends. Nothing on the site is made up: every number comes from ingested NBA data or a trained, versioned model, and the Models page shows how accurate those models really are.

![Overview page with the live score strip and the performance of the week](docs/screenshots/home.png)

> **Status:** feature-complete and running locally with live data; not deployed yet. Open release gates are in [docs/release-readiness.md](docs/release-readiness.md).

## What you can do on the site

| Page | What it shows |
|---|---|
| **Overview** | Live scores during games, the performance of the week, league leaders and upcoming games |
| **Players** | Every player since 1946-47: searchable, sortable, with an all-time view by career totals |
| **Player profiles** | Season averages, recent games, trends, the full game log and season-by-season career |
| **Predictions** | The next-game forecast for any player, with likely ranges, what it is based on, and who has guarded him before |
| **Games** | Box scores, predicted final scores and win chances, and how each prediction did afterwards |
| **Teams** | Rosters with season stats, home and away splits, and recent fan posts |
| **Compare** | Two players side by side, with a percentile radar |
| **Models** | Accuracy on a season the models never saw, live accuracy since release, and every past release |

<table>
  <tr>
    <td><img src="docs/screenshots/predict.png" alt="Predictions page: Luka Dončić's forecast against Houston with likely ranges"></td>
    <td><img src="docs/screenshots/player.png" alt="Player profile for Luka Dončić with season averages"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/game.png" alt="Game page scoring a finished prediction: the favorite lost and both scores landed inside their ranges"></td>
    <td><img src="docs/screenshots/models.png" alt="Models page comparing each stat's accuracy with a simple average"></td>
  </tr>
</table>

The game page above shows the honest side: the Nuggets were given a 60% chance and lost, and the page says so.

## How well it works

**Tested once on the 2025-26 season**, which the models never saw while being trained or chosen. "Simple average" is the player's last 10 games, the baseline any model has to beat.

| Stat | Model | Average miss | Simple average | Improvement | Inside the 80% range |
|---|---|---|---|---|---|
| Minutes | XGBoost | 4.61 | 5.21 | 11.5% | 80.6% |
| Points | XGBoost | 4.47 | 4.69 | 4.6% | 80.6% |
| Rebounds | XGBoost | 1.86 | 1.94 | 4.0% | 80.3% |
| Assists | XGBoost | 1.33 | 1.37 | 3.4% | 80.1% |
| 3-pointers | XGBoost | 0.89 | 0.90 | 1.9% | 80.8% |
| Steals | Ridge regression | 0.72 | 0.74 | 3.1% | 79.9% |
| Blocks | Simple average | 0.51 | 0.51 | none | 82.0% |

27,999 player-games, release 2026.11.14-1. Blocks keep the simple average because no model beat it. Game forecasts miss each team's score by 9.48 points (the simple average misses by 10.51) and pick the winner 68.1% of the time, against 55.4% for always picking the home team.

**Live since release**, scored automatically after each game (as of 2026-11-29):

| | Live | 2025-26 test |
|---|---|---|
| Points, average miss | 4.01 | 4.47 |
| Points inside the range | 81.7% | 80.6% |
| Rebounds, average miss | 1.83 | 1.86 |
| Assists, average miss | 1.36 | 1.33 |
| Correct winner | 63.6% | 68.1% |

431 player forecasts from 32 games, and 107 game forecasts. These are early numbers: win chances trail the test season so far, which is within normal swings for 107 games (details below).

## What was tried, and what didn't make the cut

Every idea is tested on a validation season before it can ship, and the test season is used once per release. Ideas that don't help stay out, even when they took real work.

- **Forecast ranges sized by the forecast itself — shipped.** Ranges used to be sized by expected minutes, so a star expected to score 28 got the same width as a player expected to score 12, and stars' real totals fell outside too often. Sizing each range by its own forecast raised 20+ point scorers' coverage on validation from 72.8% to 76.5% for points and from 73.9% to 80.6% for assists. Live, points ranges now hold 81.7% against an 80% target.
- **Missing players — shipped.** Forecasts account for rotation players missing from either team, from the ESPN injury report and trades. Test-season points error fell from 4.550 to 4.471.
- **Defender matchups — not used.** 1.35 million rows of NBA tracking data on who guarded whom, with features built only from earlier games. With and without them, no stat improved by even 0.5%, and rebounds got slightly worse, so the model doesn't use them. Past defenders still appear on the Predictions page as context.
- **Season-aware win chances — not used.** Softening early-season win chances, when team averages rest on few games, gained 0.001 Brier on validation, with a range that included zero.
- **This season's league home record — not used.** Home teams are winning less often this season than in any season in the data. Giving the model the league's home record so far changed nothing on validation: training seasons varied too little for it to learn from.

Full method, numbers and limits: [Model methodology](docs/model-methodology.md).

## How it's built

```mermaid
flowchart LR
    NBA[(stats.nba.com<br/>via nba_api)]
    ESPN[(ESPN injury report)]
    subgraph Worker["Sync worker"]
        SYNC[Scheduled jobs<br/>throttle · retry · validate]
        LIVE[Live scores<br/>every few seconds]
        SCORE[Scores finished forecasts]
    end
    PG[(PostgreSQL 16)]
    subgraph ML["ML pipeline (CLI)"]
        TRAIN[Features · training · selection · ranges]
        ART[(Versioned model releases)]
    end
    subgraph API["FastAPI"]
        SVC[Services · cache keyed by data version]
        INF[Inference from the active release]
    end
    WEB[Next.js site]

    NBA --> SYNC --> PG
    NBA --> LIVE --> PG
    ESPN --> SYNC
    SCORE --> PG
    PG --> TRAIN --> ART
    ART --> INF
    PG --> SVC
    INF --> SVC
    SVC --> WEB
```

- **Data:** 10,521 games and 224,466 player box score lines from 2018-19 to today, every player's career back to 1946-47 (43,264 season rows), and NBA tracking data for more than 7,000 games. A sync worker keeps it current: schedules, box scores, live scores during games, injuries and fan posts, with throttling and retries so stats.nba.com doesn't block it.
- **No peeking at the future:** every feature uses only games played before the one being predicted. Tests check that a game's own result can never reach its forecast, and that live forecasts see exactly the same inputs as training did.
- **Predictions are never rewritten:** each forecast is stored with the inputs it was made from and the model release that made it. When newer information arrives, a new forecast replaces it without erasing the old one, so live accuracy can't be quietly improved after the fact.
- **Model releases:** each training run produces a versioned release whose files are checked by SHA-256 and feature list before they can serve. A release goes live only by an explicit command, and the previous one can be restored the same way.
- **Nothing expensive over the web:** ingestion, training and activation are command-line jobs only. The public API reads data and creates forecasts, with rate limits.

Stack: Next.js · TypeScript · Tailwind · shadcn/ui · Framer Motion · Recharts · TanStack Query — FastAPI · Pydantic · SQLAlchemy · Alembic · PostgreSQL 16 — pandas · scikit-learn · XGBoost — nba_api.

## Quality checks

Every push to `main` runs, in GitHub Actions:

- 450 backend tests: unit, integration and database migrations
- 67 frontend unit tests, with 91% statement coverage
- 546 end-to-end tests at four screen sizes, each page checked for accessibility (WCAG 2.2 AA) in light and dark themes
- A full-stack test of the prediction workflow against the real backend
- Linting, type checks, a check that the frontend's API types match the backend, container builds, and checks for vulnerable dependencies and leaked secrets

Results and benchmarks: [Test report](docs/test-report.md). Accessibility work: [Accessibility report](docs/accessibility-report.md).

<p align="center"><img src="docs/screenshots/home-phone.png" alt="Overview on a phone" width="300"></p>

## Documentation

| Document | Contents |
|---|---|
| [Setup](docs/setup.md) | Clean setup from a fresh checkout: database, environment, model release, startup |
| [Deployment](docs/deployment.md) | Packaging, migrations, model artifacts, backups, monitoring, rollback |
| [Release readiness](docs/release-readiness.md) | Release gates, evidence and open blockers |
| [Architecture](docs/architecture.md) | Five-layer system diagram, data source findings, repository layout |
| [Data ownership](docs/data-ownership.md) | Source of truth, statistic definitions, state boundaries |
| [Data synchronization](docs/data-synchronization.md) | Scheduler, game lifecycle, freshness, prediction refresh |
| [Database](docs/database.md) | Schema and ER diagram |
| [API contracts](docs/api-contracts.md) | Endpoints, errors, caching, per-screen data loading |
| [Model methodology](docs/model-methodology.md) | Features, leakage controls, models, intervals, evaluation |
| [Frontend](docs/frontend.md) | Design system, accessibility, motion, components |
| [Decisions](docs/decisions/) | Architecture decision records |
| [Implementation status](docs/implementation-status.md) | Phase ledger, quality gates, session log |
| [Redesign plan](docs/redesign-plan.md) | Product redesign audit and phases |

## Local development

Full instructions, including how to get a model release, are in [docs/setup.md](docs/setup.md). Requirements: Python 3.12, Node 22+, PostgreSQL 16.

## Tests

```bash
cd backend && .venv/bin/pytest            # needs a local PostgreSQL; recreates nba_intelligence_test
cd frontend && npm run lint && npm run typecheck && npm test && npm run test:e2e
```

`test:e2e` uses a synthetic stub API, so it runs without a database. Live checks compare pages with the real API (backend running on port 8000):

```bash
cd frontend && npx playwright test -c playwright.live.config.ts
```

After changing an API model, regenerate the contract and frontend types (CI checks both):

```bash
cd backend && .venv/bin/python -m app.cli openapi > openapi.json
cd ../frontend && npm run api:types
```
