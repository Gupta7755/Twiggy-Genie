# Putting Twiggy Genie online with Render

Render is a hosting service. It reads [render.yaml](render.yaml) from this GitHub repo and creates everything listed there. Render calls this file a **Blueprint**.

Commands below are for **PowerShell** on Windows. Prices and limits were checked on 26 December 2026.

## What gets created

```
Browser, Cursor or MCP Inspector
            |
            |  https://<your-name>.onrender.com
            v
  twiggy-genie   (web service: runs the Dockerfile)
            |
            |  DATABASE_URL, filled in by Render
            v
  twiggy-db      (Postgres database)
```

MongoDB and Redis are not created. They are optional, and the app runs without them.

## render.yaml, line by line

The file has two lists: `databases` and `services`. Each item that starts with `-` is one object that Render creates.

### Object 1: the database

| Line | Meaning |
|---|---|
| `name: twiggy-db` | Its name in Render. The web service uses this name to find it. |
| `plan: free` | The size and price. See [Plans](#plans). |
| `region: singapore` | Where it runs. See [Region](#region). |
| `databaseName: twiggy` | The name of the database inside Postgres. |

Render creates the username and password. They are never written in this repo.

### Object 2: the web service

| Line | Meaning |
|---|---|
| `type: web` | A server that people can reach from the internet. |
| `name: twiggy-genie` | Its name, also used in the web address. |
| `runtime: docker` | Build it from a Dockerfile. |
| `plan: free` | The size and price. |
| `region: singapore` | Keep this the same as the database. |
| `dockerfilePath: ./twiggy-genie/Dockerfile` | Where the Dockerfile is, starting from the top of the repo. |
| `dockerContext: ./twiggy-genie` | The folder the Dockerfile can copy files from. |
| `healthCheckPath: /health` | The page Render opens to check that the app works. |
| `envVars` | Settings given to the app. See below. |

### Settings (environment variables)

| Setting | Who fills it in | Needed? |
|---|---|---|
| `DATABASE_URL` | Render, through `fromDatabase` in `render.yaml` | Yes |
| `RENDER_EXTERNAL_HOSTNAME` | Render, automatically. The app uses it as its web address. | Yes |
| `PORT` | Render, automatically | Yes |
| `PUBLIC_HOST` | You, only if you use your own domain. No `https://`. | No |
| `SIMULATOR_SPEED` | You. `15` delivers a 30-minute order in 2 minutes. | No |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | You, once the Genie chat is built | Not yet |

To add one: open `twiggy-genie` in Render, go to **Environment**, add it and save.

**Never put a key or password in `render.yaml`.** This repo is public.

## Region

The region is the place where the servers are.

| Value | Place |
|---|---|
| `singapore` | Singapore. The closest to India, so we use this one. |
| `frankfurt` | Germany |
| `oregon` | USA, west. Used if you leave the line out. |
| `ohio` | USA |
| `virginia` | USA, east |

- Use the **same region** for both objects, so they can connect privately and quickly.
- The region **cannot be changed later**. You would have to delete the object and create it again.

## Plans

| Object | Plan | Price per month | Limits |
|---|---|---|---|
| Web service | `free` | $0 | Sleeps after 15 minutes without visitors. 750 hours a month. |
| Web service | `0.5c-512mb` | $7 | Does not sleep. |
| Database | `free` | $0 | 1 GB. Expires after 30 days, then is deleted 14 days later. No backups. One per workspace. |
| Database | `0.1c-256mb` | $6, plus storage | Does not expire. |

**Before the hidden tests, use the $7 web plan.** Render says waking takes about a minute, and the app itself took 68 seconds to start in our test with similar limits. A test could give up before then.

## Put it online, step by step

### 1. Check the code is on GitHub

Render builds from GitHub, not from your computer.

```powershell
cd C:\Users\rahul\Desktop\open_india_ai
git status
git log origin/main --oneline -3
```

If you have changes to send:

```powershell
git add render.yaml render.md twiggy-genie
git commit -m "Describe your change"
git push origin main
```

`.env` is ignored by git, so it is not sent.

### 2. Create everything on Render

1. Open <https://render.com/deploy?repo=https://github.com/Gupta7755/Twiggy-Genie>
2. Sign in with GitHub, or create an account.
3. Check that it lists `twiggy-genie` and `twiggy-db`, both on the free plan.
4. Click the button to apply or deploy.
5. Wait until `twiggy-genie` shows **Live**. The first build can take several minutes.

On every start, the app creates its tables and loads the 120 restaurants and 3,000 dishes. You do not need to run anything for that.

### 3. Check that it works

Copy the address from the top of the `twiggy-genie` page and put it in the first line:

```powershell
$site = "https://YOUR-NAME.onrender.com"
Invoke-RestMethod "$site/health" -TimeoutSec 180 | ConvertTo-Json
```

You should see `"ok": true`, `"restaurants": 120` and `"dishes": 3000`. It is normal for `mongodb` and `redis` to say `off`.

### 4. Create a test user

```powershell
$body = '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru"}'
$token = (Invoke-RestMethod "$site/api/eval/token" -Method Post -ContentType "application/json" -Body $body).token
```

The token works like a password for this test user, for 7 days. Do not share it.

### 5. Place an order with MCP Inspector

This needs Node.js. Run these in the same PowerShell window, one at a time:

```powershell
# List the eight tools
npx -y "@modelcontextprotocol/inspector" --cli "$site/mcp" --transport http --header "Authorization: Bearer $token" --method tools/list

# Put two dosas in the cart
npx -y "@modelcontextprotocol/inspector" --cli "$site/mcp" --transport http --header "Authorization: Bearer $token" --method tools/call --tool-name add_to_cart --tool-arg dish_id=D0001 quantity=2

# Preview the order
npx -y "@modelcontextprotocol/inspector" --cli "$site/mcp" --transport http --header "Authorization: Bearer $token" --method tools/call --tool-name preview_order
```

Copy the `confirmation_id` from the last answer. It starts with `cnf_` and works for 10 minutes.

```powershell
$confirmation = "cnf_PASTE_IT_HERE"
npx -y "@modelcontextprotocol/inspector" --cli "$site/mcp" --transport http --header "Authorization: Bearer $token" --method tools/call --tool-name place_order --tool-arg "confirmation_id=$confirmation"
```

`"status": "PLACED"` means the live site works from start to finish.

To use the Inspector in a browser instead, run `npx -y "@modelcontextprotocol/inspector"`, choose **Streamable HTTP**, enter `https://YOUR-NAME.onrender.com/mcp`, and add the header `Authorization` with the value `Bearer <your token>`.

## Later changes

**New code:** push to `main`, and Render builds and starts the new version.

**Stop the sleeping:** in `render.yaml`, under `services`, change `plan: free` to `plan: 0.5c-512mb`, then commit and push. Render will need your payment details.

**Go back to an older version:** open `twiggy-genie` in Render, find the older deploy under **Events**, and choose **Rollback**. This brings back old code, not old data.

**Remove everything:** delete both `twiggy-genie` and `twiggy-db` in their Render settings. This deletes all users and orders.

## If something goes wrong

Open `twiggy-genie` in Render and read **Logs** first.

| What you see | Cause | Fix |
|---|---|---|
| The first visit takes a minute or two | The free server was asleep | Wait, or use the $7 plan |
| `database_url Field required` | `DATABASE_URL` is missing | Check that `twiggy-db` exists, then deploy the Blueprint again |
| `/mcp` answers **421** | The web address does not match | Remove `PUBLIC_HOST`, or set it to your exact domain without `https://` |
| `/mcp` answers **401** | The token is missing, wrong or expired | Create a new one (step 4) |
| `/api/eval/token` answers **429** | Too many test users in one minute | Wait a minute |
| `/health` answers **503** | The app cannot reach Postgres | Check that `twiggy-db` is available and has not expired |
| Render cannot find the Dockerfile | A path in `render.yaml` is wrong | Paths start from the top of the repo: `./twiggy-genie/...` |

## Try the same image on your computer first

Start Docker Desktop, then:

```powershell
cd C:\Users\rahul\Desktop\open_india_ai\twiggy-genie
docker compose up -d
docker build -t twiggy-genie:local .
docker run --rm -p 8000:8000 --network twiggy-genie_default -e DATABASE_URL=postgresql://twiggy:twiggy_local@postgres:5432/twiggy twiggy-genie:local
```

Leave it running, open a second PowerShell window, and follow steps 3 to 5 with `$site = "http://localhost:8000"`. Press Ctrl+C in the first window to stop it.

## Render's own pages

- [Blueprint file reference](https://render.com/docs/blueprint-spec)
- [Free plan limits](https://render.com/docs/free)
- [Prices](https://render.com/pricing)
- [Automatic settings](https://render.com/docs/environment-variables)
