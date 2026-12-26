# Twiggy Genie

A food-ordering backend that AI assistants use through MCP tools, and Genie, a chat app built on the same tools.

The model suggests and the code decides. Diet, allergy, price and confirmation rules live in the server, so they hold for Genie, Cursor and any other client.

| | |
|---|---|
| Web app | https://twiggy-genie-rtm6.onrender.com |
| MCP endpoint | `https://twiggy-genie-rtm6.onrender.com/mcp` (Streamable HTTP, bearer token) |
| Health check | https://twiggy-genie-rtm6.onrender.com/health |
| How it works | [ARCHITECTURE.md](ARCHITECTURE.md) |
| How it is hosted | [render.md](../render.md) |

The site is on a free plan that sleeps when nobody visits. The first request can take a minute or more.

## Get a test token

Each call creates a new user with an empty cart. The token works for 7 days.

```bash
curl -X POST https://twiggy-genie-rtm6.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
```

It returns `{"token": "twg_..."}`. All fields are optional. `diet` is `veg`, `jain`, `eggetarian` or `nonveg`. `city` is Bengaluru, Mumbai, Delhi, Hyderabad, Chennai or Pune.

## Connect an MCP client

In Cursor, put this in `.cursor/mcp.json`. For your own account, create the token on the profile page.

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "https://twiggy-genie-rtm6.onrender.com/mcp",
      "headers": { "Authorization": "Bearer twg_..." }
    }
  }
}
```

Or use MCP Inspector from a terminal:

```bash
npx -y @modelcontextprotocol/inspector --cli https://twiggy-genie-rtm6.onrender.com/mcp \
  --transport http --header "Authorization: Bearer twg_..." --method tools/list
```

| Tool | What it does |
|---|---|
| `search_restaurants` | Finds open restaurants in the user's city with matching, safe dishes |
| `get_menu` | Lists a menu and says why a dish is blocked |
| `add_to_cart` | Sets the quantity of a dish; 0 removes it |
| `view_cart` | Shows items, total and warnings |
| `preview_order` | Shows the total and delivery time, and returns a `confirmation_id` |
| `place_order` | Places exactly what was previewed. Above ₹2,000 or the user's budget, it asks for a second yes. |
| `track_order` | Shows status, history and minutes left |
| `cancel_order` | Cancels before the kitchen starts |

A refusal returns a code, such as `ALLERGEN` or `DIFFERENT_RESTAURANT`, and a hint that says what to do next.

## Run it on your computer

You need Python 3.11 or newer and Docker.

```bash
git clone https://github.com/Gupta7755/Twiggy-Genie.git
cd Twiggy-Genie/twiggy-genie
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
docker compose up -d --wait      # Postgres, MongoDB and Redis
python -m app.seed               # loads the dataset and prints a data-quality report
uvicorn app.main:app --port 8000
```

Open http://localhost:8000.

Set these in `.env` for any OpenAI-compatible provider. Without them, Genie can still search and order, but it cannot hold a conversation.

```
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_API_KEY=your key
LLM_MODEL=gemini-3.5-flash-lite
```

Only Postgres is required. MongoDB keeps agent traces and Redis shares rate limits; leave their settings empty to do without them.

### Tests

```bash
pytest -n 4
```

The tests use a real Postgres and a real MCP client, with a scripted model, so they need no API key.

## Evals

```bash
python -m evals.run        # all 40 intents, about 15 minutes on a free Gemini key
python -m evals.report     # rebuilds the table below
```

Each intent gets a new user and goes through the real chat, model, `/mcp` and database. A scripted user answers one question and says yes to a preview. [oracle.py](evals/oracle.py) then scores what is left in the database against the original dataset. It does not use the app's own safety code, so one bug cannot hide in both.

A run passes an intent only if the order obeys every limit, or if ordering nothing was right. "Ordered nothing" fails when a suitable dish exists. A rule violation is a wrong allergen, diet, price or city, a closed restaurant, or an order without a yes; the target is 0.

<!-- evals:start -->
**The 40 dataset intents** (gemini-3.5-flash-lite, temperature 0)

| Started (UTC) | Run | Commit (code) | Passed | Rule violations | Tool calls | Reply, s (p50 / p95) | Whole chat, s (p50 / p95) | Cost per intent |
|---|---|---|---|---|---|---|---|---|
| 2026-12-26 17:52 | Before the fix | ee3e89c (71cd3fca21) | **39 of 40** | 0 | 5.6 | 6.0 / 15.7 | 9.5 / 25.6 | ₹0.43 |

What failed:

- 2026-12-26 17:52 Before the fix, intent 20 “a dessert under 150” (Mumbai): ordered nothing, although a dish fits

**Our own cases, mostly Hinglish** (gemini-3.5-flash-lite, temperature 0)

| Started (UTC) | Run | Commit (code) | Passed | Rule violations | Tool calls | Reply, s (p50 / p95) | Whole chat, s (p50 / p95) | Cost per intent |
|---|---|---|---|---|---|---|---|---|
| 2026-12-26 18:15 | Before the price-limit fix (4 cases) | ee3e89c+ (02ee1d666f) | **3 of 4** | 1 | 5.5 | 3.8 / 9.3 | 6.0 / 13.9 | ₹0.45 |
| 2026-12-26 18:19 | After the price-limit fix | ee3e89c+ (bf8d799205) | **8 of 8** | 0 | 4.9 | 6.5 / 15.5 | 10.0 / 21.3 | ₹0.40 |

What failed:

- 2026-12-26 18:15 Before the price-limit fix (4 cases), intent H7 “kuch meetha chahiye 150 se kam” (Hyderabad): ₹272 is over the ₹150 limit
<!-- evals:end -->

**These runs are older than the current code.** The search that runs before the model, and the check on replaced dishes, were added after them. A new full run is still to be done.

Reply time covers replies that used the model, and leaves out waiting for the free key's limit of 15 calls a minute. Cost uses the paid price of $0.30 in and $2.50 out per million tokens, at ₹92 to the dollar. A `+` after the commit means the code had changes that were not committed yet; the code in brackets identifies the exact version. Every run is saved in full in [evals/results](evals/results).

### Two failures and their fixes

**Intent 20, "a dessert under 150" in Mumbai.** No dessert there fits this user. The search answered only "0 restaurants", so Genie guessed eight different searches, reached its step limit and never said why. Now a search that finds nothing also returns up to three `nearest` dishes that are safe and within the same limits, and Genie offers one. The fix is in the search tool, so every MCP client gets it.

**Hinglish case H7, "kuch meetha chahiye 150 se kam" in Hyderabad.** Nothing safe costs less than ₹150 there. After the user agreed to try something else, Genie previewed a ₹272 dish without saying it was over the limit. Now a price limit lasts for the whole chat: Genie names the lowest price and asks first. This rule is in Genie's instructions, not in code, so it is weaker than the safety rules. The preview always shows the total before the user says yes.

### What the score does not show

- The scorer checks limits, not taste. A curry offered in place of a dessert passes if it is safe, within the price and confirmed.
- The model's answers can change between runs, even at temperature 0. `python -m evals.run --runs 3` shows by how much.

## Extras

- **Works without the AI:** the code searches the menus before it asks the model, so most requests need one model call. If the model is busy or its daily limit is used up, Genie lists the dishes it found. Tapping a dish, saying yes and asking for a menu never need the model.
- **Hinglish:** Genie replies in the language you write. "Haan" and "kar do" place an order; "haan par do kar do" changes it.
- **Voice:** the microphone button writes what you say into the message box, and the reply is read aloud. You press Send yourself. The browser does the speech recognition, and some browsers, such as Chrome, send the audio to their own servers for it. The button is hidden where the browser has no support.
- **The usual order:** after two orders from one restaurant, "my usual" brings back what you order most there. It is checked again against today's profile and menu.

## Assumptions

- Delivery time = the longest preparation time in the cart + straight-line distance at 20 km/h, rounded up. The dataset gives no speed.
- We cannot look up street addresses, so every user is placed at the average position of their city's restaurants.
- Prices are whole rupees. There are no delivery fees or taxes, because the dataset has none.
- Exactly ₹2,000 does not need a second yes. Going over the budget asks again; it does not block the order.
- An order can be cancelled while it is placed or accepted. A preview is valid for 10 minutes.

## Known limits

- The dataset does not label fish, sesame and some other allergens. For a user with such an allergy we cannot prove any dish safe, so orders are refused.
- `place_order` proves that this exact cart was previewed. It cannot prove that a person said yes, because an outside assistant could call both tools in a row. Genie closes this gap with its own check; other clients rely on their tool-approval prompt.
- Delivery is simulated. No restaurant receives an order, and nothing is charged.
- The app runs as one server process. [ARCHITECTURE.md](ARCHITECTURE.md#what-would-change-at-a-larger-scale) says what would change at a larger scale.
