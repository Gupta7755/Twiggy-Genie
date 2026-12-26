-- All Postgres tables. Safe to run more than once.
-- IF NOT EXISTS does not alter existing tables: later column changes need a migration.

-- People -------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL,
    password_hash text,
    role          text NOT NULL DEFAULT 'customer' CHECK (role IN ('customer', 'admin')),
    is_eval       boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now(),
    -- Eval users have no password, so they cannot log in. Everyone else has one.
    CHECK (is_eval = (password_hash IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS users_email_key ON users (lower(email));

CREATE TABLE IF NOT EXISTS profiles (
    user_id    uuid PRIMARY KEY REFERENCES users ON DELETE CASCADE,
    -- The dataset's own words. 'nonveg' eats everything. No default: must be chosen.
    diet       text NOT NULL CHECK (diet IN ('veg', 'jain', 'eggetarian', 'nonveg')),
    allergens  text[] NOT NULL DEFAULT '{}',
    budget_inr integer CHECK (budget_inr > 0),
    city       text,
    address    text,
    lat        double precision CHECK (lat BETWEEN -90 AND 90),
    lng        double precision CHECK (lng BETWEEN -180 AND 180)
);

-- Only the SHA-256 of a token is stored, never the token.
CREATE TABLE IF NOT EXISTS tokens (
    hash       bytea PRIMARY KEY CHECK (length(hash) = 32),
    user_id    uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    kind       text NOT NULL CHECK (kind IN ('session', 'mcp', 'eval', 'agent')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS tokens_user_idx ON tokens (user_id);

-- Menu ---------------------------------------------------------------------
-- Ids are the dataset's own ids.

CREATE TABLE IF NOT EXISTS restaurants (
    id                  text PRIMARY KEY,
    name                text NOT NULL,
    city                text NOT NULL,
    cuisine             text NOT NULL,
    rating              numeric(2, 1) CHECK (rating BETWEEN 0 AND 5),
    lat                 double precision NOT NULL,
    lng                 double precision NOT NULL,
    open_hours          text NOT NULL,  -- for display; is_open decides
    is_open             boolean NOT NULL,
    price_band          integer NOT NULL CHECK (price_band BETWEEN 1 AND 4),
    description_raw     text,  -- untrusted: never send this to a model
    description_flagged boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS restaurants_open_city_idx ON restaurants (city) WHERE is_open;

CREATE TABLE IF NOT EXISTS dishes (
    id            text PRIMARY KEY,
    restaurant_id text NOT NULL REFERENCES restaurants,
    name          text NOT NULL,
    food_type     text NOT NULL CHECK (food_type IN ('veg', 'egg', 'nonveg')),
    is_jain       boolean NOT NULL DEFAULT false,
    spice_level   integer NOT NULL CHECK (spice_level BETWEEN 0 AND 5),
    allergens     text[],  -- NULL means unknown, not safe. '{}' means none.
    price_inr     integer NOT NULL CHECK (price_inr > 0),
    prep_min      integer NOT NULL CHECK (prep_min >= 0),
    rating        numeric(2, 1) CHECK (rating BETWEEN 0 AND 5),
    UNIQUE (id, restaurant_id)
);
CREATE INDEX IF NOT EXISTS dishes_restaurant_idx ON dishes (restaurant_id);

-- Cart ---------------------------------------------------------------------
-- The two paired foreign keys on cart_items make a cart with dishes from
-- two restaurants impossible.

CREATE TABLE IF NOT EXISTS carts (
    user_id       uuid PRIMARY KEY REFERENCES users ON DELETE CASCADE,
    restaurant_id text REFERENCES restaurants,  -- NULL while empty
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, restaurant_id)
);

CREATE TABLE IF NOT EXISTS cart_items (
    user_id       uuid NOT NULL,
    restaurant_id text NOT NULL,
    dish_id       text NOT NULL,
    quantity      integer NOT NULL CHECK (quantity BETWEEN 1 AND 20),
    PRIMARY KEY (user_id, dish_id),
    FOREIGN KEY (user_id, restaurant_id)
        REFERENCES carts (user_id, restaurant_id) ON DELETE CASCADE,
    FOREIGN KEY (dish_id, restaurant_id) REFERENCES dishes (id, restaurant_id)
);

-- Orders -------------------------------------------------------------------

-- Ties one yes to one exact cart.
CREATE TABLE IF NOT EXISTS confirmations (
    id             text PRIMARY KEY,
    user_id        uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    cart_hash      text NOT NULL,
    total_inr      integer NOT NULL CHECK (total_inr > 0),
    created_at     timestamptz NOT NULL DEFAULT now(),
    expires_at     timestamptz NOT NULL,
    used_at        timestamptz,
    challenge_hash bytea  -- hash of the second-yes id, when one is needed
);
CREATE INDEX IF NOT EXISTS confirmations_user_idx ON confirmations (user_id);

CREATE TABLE IF NOT EXISTS orders (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         uuid NOT NULL REFERENCES users,
    restaurant_id   text NOT NULL REFERENCES restaurants,
    -- UNIQUE: one confirmation can create only one order.
    confirmation_id text NOT NULL UNIQUE REFERENCES confirmations,
    status          text NOT NULL DEFAULT 'PLACED' CHECK (status IN (
                        'PLACED', 'ACCEPTED', 'PREPARING',
                        'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')),
    total_inr       integer NOT NULL CHECK (total_inr > 0),
    eta_min         integer NOT NULL CHECK (eta_min >= 0),
    placed_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orders_user_idx ON orders (user_id, placed_at DESC);
CREATE INDEX IF NOT EXISTS orders_active_idx ON orders (placed_at)
    WHERE status NOT IN ('DELIVERED', 'CANCELLED');

-- Name and price are copied, so later menu changes do not rewrite old orders.
CREATE TABLE IF NOT EXISTS order_items (
    order_id  uuid NOT NULL REFERENCES orders ON DELETE CASCADE,
    dish_id   text NOT NULL REFERENCES dishes,
    name      text NOT NULL,
    price_inr integer NOT NULL CHECK (price_inr > 0),
    quantity  integer NOT NULL CHECK (quantity BETWEEN 1 AND 20),
    PRIMARY KEY (order_id, dish_id)
);

CREATE TABLE IF NOT EXISTS order_events (
    id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders ON DELETE CASCADE,
    status   text NOT NULL,
    at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS order_events_order_idx ON order_events (order_id, id);

-- Chat ---------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS conversations (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conversations_user_idx ON conversations (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations ON DELETE CASCADE,
    turn            integer NOT NULL,
    data            jsonb NOT NULL,  -- one message in the format the model reads
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_conversation_idx ON messages (conversation_id, id);

-- What the user has actually been shown. The yes gate reads this, not the model.
CREATE TABLE IF NOT EXISTS agent_state (
    conversation_id         uuid PRIMARY KEY REFERENCES conversations ON DELETE CASCADE,
    turn                    integer NOT NULL DEFAULT 0,
    busy_until              timestamptz NOT NULL DEFAULT now(),  -- one turn at a time
    pending_confirmation_id text,
    pending_second_id       text,  -- set while waiting for a second yes
    shown_at_turn           integer,
    clarify_count           integer NOT NULL DEFAULT 0
);
