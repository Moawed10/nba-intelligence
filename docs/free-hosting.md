# Free hosting: Vercel and Neon

Puts the site online without paying for a server. This is the alternative to [hosting.md](hosting.md), which runs everything on one rented server. Nothing here has been deployed yet: it has been built and compared on the development Mac only.

| Part | Where | What it does |
|---|---|---|
| Site | Vercel, project root `frontend` | The pages |
| API | Vercel, project root `backend` | Reads the online copy. Never runs a model and never writes |
| Online copy | Neon Free | A compact copy of the database, about 220 MB |
| Full database, worker, models | The Mac | Collects the data, makes and scores every forecast, sends changes to the copy |

## What is different online

- **Live scores arrive every 3 minutes** and show their age ("updated 2 min ago") instead of a running clock. After 10 minutes without news they read "updates delayed".
- **While the Mac is asleep the site stays up** with the last data it received.
- **Only the final version of each forecast is shown.** Earlier versions stay on the Mac.
- **Forecasts appear about two days before tip-off**, when the worker makes them. The local site can also make one on request for games further away.

## Free limits to stay under

| Limit | Allowance | How this stays under it |
|---|---|---|
| Neon storage | 1 GB | About 220 MB, estimated to grow about 20 MB a month in season |
| Neon compute | 100 CU-hours a month | At the smallest size (0.25 CU) that is 400 hours awake. The copy is updated every 3 minutes around games and hourly otherwise, so it can sleep in between. Visitors also wake it |
| Neon transfer | 5 GB a month | Updates flow in; only page data flows out |
| Vercel CPU | 4 hours a month | Live pages refresh once a minute instead of every 5 seconds |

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
   | `NEXT_PUBLIC_LIVE_UPDATES` | `snapshot` |
   | `NEXT_PUBLIC_CONTACT_EMAIL` | the support address |

6. **Keep it updated.** Run `sh backend/scripts/launchd.sh install` again. With the online address set, it also starts the job that sends changes.

## Looking after it

- `app.cli online push` sends changes now. With no changes it never contacts Neon.
- After a database migration or a change to `app/online/schema.py`, recreate the copy with `app.cli online build --yes`. The site has no data for the minute or so this takes.
- The copy is disposable: the Mac's database is the original and is only ever read.

## Not tested yet

- Anything on Vercel or Neon themselves, including speed on the smallest Neon size and how long the first visit after a quiet spell takes.
- Whether the NBA's image server answers Vercel. If it refuses, players show their initials.
- The real monthly use of the free allowances.
