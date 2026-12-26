# Free hosting: Vercel and Neon

Puts the site online without paying for a server. This is the alternative to [hosting.md](hosting.md), which runs everything on one rented server. Nothing here has been deployed yet: it has been built and tested on the development Mac only.

| Part | Where | What it does |
|---|---|---|
| Site | Vercel, project root `frontend` | The pages |
| API | Vercel, project root `backend` | Reads the online copy and the NBA's live feed. Never runs a model and never writes |
| Online copy | Neon Free | A compact copy of the database, about 240 MB with the models |
| Full database, worker, models | The Mac | Collects the data, makes and scores every forecast, sends changes to the copy |
| Standby | GitHub Actions | Keeps the copy going while the Mac sleeps |

## Live games

`/api/v1/games/live` reads scores, clocks and stoppages from `cdn.nba.com` itself. One reading serves every visitor for about 4 seconds, and it uses no database. Pages ask for it every 5 seconds during games, so the clock runs as it does locally, whether or not the Mac is on. If the feed refuses, pages fall back to the last score the Mac sent and say how old it is ("updated 4 min ago"), without a running clock.

The browser never calls the NBA. The games come from the NBA's own scoreboard, so the address can't be used to ask for others.

## While the Mac sleeps

`.github/workflows/standby.yml` runs 8 times a day. It does nothing unless the Mac's last update is more than 75 minutes old. Then it stores, from `cdn.nba.com` and ESPN:

- the schedule and final scores
- full box scores, scored against the forecasts once a later run finds the same numbers
- the injury report
- player and game forecasts for the next 24 hours, using the same model as the Mac

It can't update career totals, team ratings, who guarded whom or fan posts: those need stats.nba.com, which refuses GitHub's servers (checked 2026-12-23), or the Mac's own accounts. It also doesn't redo a forecast when new injury news arrives.

When the Mac wakes, it first fetches what it missed. Then it copies home the forecasts made while it slept, since those can't be made again after tip-off, and sends its own numbers over everything the standby wrote.

GitHub can start scheduled jobs late at busy times, and in a public repository it turns them off after 60 days without any activity. Turn them back on in the Actions tab.

## What is different online

- **Only the final version of each forecast is shown.** Earlier versions stay on the Mac.
- **Forecasts appear one to two days before tip-off.** The local site can also make one on request for games further away.

## Free limits to stay under

| Limit | Allowance | How this stays under it |
|---|---|---|
| Neon storage | 1 GB | About 240 MB, estimated to grow about 20 MB a month in season |
| Neon compute | 100 CU-hours a month | At the smallest size (0.25 CU) that is 400 hours awake. The copy is updated every 3 minutes around games and hourly otherwise, so it can sleep in between. Visitors also wake it |
| Neon transfer | 5 GB a month | Updates flow in; page data flows out. A full day of standby forecasts reads about 60 MB |
| Vercel CPU | 4 hours a month | A live reading takes about 15 ms on the Mac and is shared by all visitors; whole pages reload only every 3 minutes |

Neon figures were read from its pricing page on 2026-12-23. Going over the compute or transfer limit pauses the copy until the next month, so check Neon's usage page after the first week.

## Setting it up

1. **Create the accounts (you).** Sign up at [neon.com](https://neon.com) and [vercel.com](https://vercel.com) with GitHub. Vercel's free plan is for personal, non-commercial sites.
2. **Create the database (you).** In Neon, make a project with PostgreSQL 16 or newer in a US East region, and set its compute size to 0.25 CU with autoscaling off. Copy the **direct** connection string and the **pooled** one (its host contains `-pooler`).
3. **Fill it from the Mac.** Put the direct string in `backend/.env` as `NBA_ONLINE_DATABASE_URL=...` (Git ignores that file), then:

   ```bash
   cd ~/Projects/nba-intelligence/backend && .venv/bin/python -m app.cli online build
   ```

   The first copy sends everything. It refuses any database that already holds tables it did not create.
4. **Create the API project in Vercel (you).** Import the GitHub repository, set the root directory to `backend`, and add:

   | Setting | Value |
   |---|---|
   | `NBA_DATABASE_URL` | the **pooled** string |
   | `NBA_READ_ONLY` | `true` |
   | `NBA_API_DOCS_ENABLED` | `false` |
   | `NBA_PHOTOS_DIR` | `/tmp/photos` |

   Pick the function region nearest the database. Check `https://<api-project>.vercel.app/api/v1/readiness`.
5. **Create the site project in Vercel (you).** Import the same repository again with the root directory `frontend`, and add:

   | Setting | Value |
   |---|---|
   | `API_INTERNAL_URL` | `https://<api-project>.vercel.app` |
   | `NEXT_PUBLIC_ONLINE_COPY` | `true` |
   | `NEXT_PUBLIC_CONTACT_EMAIL` | the support address |

6. **Keep it updated.** Run `sh backend/scripts/launchd.sh install` again. With the online address set, it also starts the job that sends changes.

7. **Add the standby's key (you).** On GitHub, under Settings → Secrets and variables → Actions, add a secret named `NBA_ONLINE_DATABASE_URL` with the **direct** string. Until it exists the job skips itself. Test it from the Actions tab with Run workflow: it should answer `not needed` while the Mac is on.

The repository is public, so the job's logs are too. They contain only counts and error names.

## Looking after it

- `app.cli online push` sends changes now. With no changes it never contacts Neon.
- After a database migration or a change to `app/online/schema.py`, recreate the copy with `app.cli online build --yes`. The site has no data for the minute or so this takes.
- The copy is disposable: the Mac's database is the original and is only ever read.

## Not tested yet

- Anything on Vercel or Neon themselves, including speed on the smallest Neon size and how long the first visit after a quiet spell takes.
- Whether `cdn.nba.com` answers Vercel, for live scores and photos. It answers GitHub's servers. If it refuses, live games show the last score sent and players show their initials.
- The real monthly use of the free allowances.
