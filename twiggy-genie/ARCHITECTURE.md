# Architecture

One rule shapes everything: **the model suggests, the code decides.** Outside assistants never see Genie's prompt, so any rule that lived only in a prompt would not protect their users.

## The system

```mermaid
flowchart LR
    Browser["Browser<br/>chat, cart, tracking"]
    Other["Cursor, Inspector,<br/>other MCP clients"]
    Model["AI model<br/>(OpenAI-compatible)"]

    subgraph Server["One FastAPI server"]
        Routes["Web routes<br/>api/routes.py"]
        Genie["Genie<br/>agent/agent.py"]
        MCP["/mcp, eight tools<br/>mcp_server/server.py"]
        Services["Services<br/>menu.py, orders.py, users.py"]
        Guards["Safety rules<br/>guards/guards.py"]
        Sim["Delivery simulator"]
    end

    PG[("Postgres<br/>required")]
    Mongo[("MongoDB<br/>optional: agent traces")]
    Redis[("Redis<br/>optional: rate limits")]

    Browser -->|session cookie| Routes
    Other -->|bearer token| MCP
    Routes --> Genie
    Genie <--> Model
    Genie -->|15-minute token| MCP
    Routes --> Services
    MCP --> Services
    Services --> Guards
    Services --> PG
    Sim --> PG
    Genie -.-> Mongo
    Routes -.-> Redis
```

Genie shops through `/mcp` like any other client. Web routes and MCP tools call the same service functions, so their rules cannot drift apart.

## Placing an order

```mermaid
sequenceDiagram
    actor User
    participant Genie as Genie (code)
    participant Model
    participant MCP as /mcp
    participant DB as Postgres

    User->>Genie: something spicy under 300
    Genie->>MCP: search_restaurants (code reads the request)
    Genie->>Model: message, search result, profile, cart, tools (no place_order)
    Model-->>Genie: add this dish, preview
    Genie->>MCP: add_to_cart, preview_order
    MCP->>DB: check the rules, save a confirmation
    MCP-->>Genie: total, delivery time, confirmation_id
    Genie-->>User: preview (the turn ends here)
    User->>Genie: yes
    Note over Genie: The yes gate decides. The model is not asked.
    Genie->>MCP: place_order(saved id)
    MCP->>DB: lock the cart, check everything again, create the order
    MCP-->>Genie: order id
    Genie-->>User: Order placed, live status
```

`place_order` runs these checks in one transaction, with the user's cart locked:

1. The confirmation id exists and belongs to this user.
2. It has not been used. If it created an order, the caller gets that order's id.
3. It has not expired.
4. Every dish is still safe and the restaurant is open.
5. The cart, prices and profile are the same as in the preview.
6. A total above ₹2,000 or the budget has a second yes.

A unique constraint on `orders.confirmation_id` backs this up: one confirmation can never create two orders.

## The yes gate

Genie places an order only when code finds one of these:

- The whole message is a yes ("yes", "haan", "order it"), right after a preview.
- The user pressed the Confirm button of the current preview.

"Yes, but make it two" is not a yes. We match a list of allowed words, not a list of forbidden ones: an unknown phrase then costs one more question, never a wrong order.

## Order status

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED
    PLACED --> CANCELLED
    ACCEPTED --> PREPARING
    ACCEPTED --> CANCELLED
    PREPARING --> OUT_FOR_DELIVERY
    OUT_FOR_DELIVERY --> DELIVERED
```

The simulator works out each status from the time the order was placed, so a restart loses nothing. Status updates go to the open page as server-sent events. After a lost connection, the page asks for events after the last one it saw.

## Data

```mermaid
erDiagram
    users ||--o| profiles : has
    users ||--o{ tokens : "sessions, MCP"
    users ||--|| carts : has
    carts ||--o{ cart_items : holds
    restaurants ||--o{ dishes : serves
    dishes ||--o{ cart_items : in
    users ||--o{ confirmations : previews
    confirmations ||--o| orders : "creates at most one"
    orders ||--|{ order_items : "copies name, price"
    orders ||--|{ order_events : history
    users ||--o{ conversations : chats
    conversations ||--o{ messages : holds
    conversations ||--|| agent_state : "what was shown"
```

The rules that matter most are also constraints in [schema.sql](app/schema.sql): one restaurant per cart, quantities from 1 to 20, and known statuses only.

## Decisions

| Decision | Why | What we gave up |
|---|---|---|
| Postgres for everything that matters | Orders need transactions, row locks and constraints | MongoDB and Redis are optional helpers. If one is down, ordering still works. |
| Rules in services and guards, not in prompts | They hold for every MCP client | Genie sometimes learns of a rule only when a tool refuses |
| `place_order` is never offered to Genie's model | No prompt trick can place an order | The model cannot handle an unusual yes; the user is asked again |
| Code searches before the model is asked ([lookup.py](app/services/lookup.py)) | One model call instead of three to five, and ordering works when the model does not | A small list of words and patterns to maintain |
| A dish the user did not name needs their agreement first | Genie once put rogan josh in the cart when biryani was not sold | One more question at times |
| Previews, menus and order results are written by code | The model cannot misquote a price | Their wording is fixed, in English and Hinglish |
| Restaurant descriptions never reach a model | Some contain hidden instructions. A keyword filter fails once the attacker rewords. | Genie cannot use a harmless description either |
| Unknown allergens count as unsafe | A wrong guess could hurt someone | Fewer dishes for some users |
| Chat can add an allergy but not remove one | "I'm not allergic today" must not switch off safety | Removing one takes a visit to the profile page |
| Another user's order looks like a missing one | Ids reveal nothing | Less helpful errors |
| Our own agent loop, without a framework | It is short, and each step can be read and tested | We maintain it ourselves |
| Plain JavaScript, no build step | One file to read, nothing to compile | No ready-made components |
| Evals score the database with separate code | What a model says is not proof, and shared code hides shared bugs | Two versions of the diet rules |

## Security

- Passwords use Argon2id. Sessions and tokens are random; only their SHA-256 is stored.
- The user's identity comes only from the cookie or token. No route or tool accepts a user id.
- The session cookie is `HttpOnly`, `Secure` when online, and `SameSite=Lax`.
- The page allows only its own scripts, and shows all server text as text, never as HTML.
- Logins, chat messages and test tokens have rate limits.
- Traces hold timings and tool names, not what the user wrote.

## What would change at a larger scale

| Today | Next step |
|---|---|
| One server process, with the simulator inside it | A job queue for order steps, then several servers |
| Live status checks the database for each open page | Postgres `LISTEN/NOTIFY` or Redis |
| Search filters a city's dishes in Python | Move the filters into SQL, with indexes |
| Rate limits in memory when Redis is off | Turn Redis on; it is already supported |
