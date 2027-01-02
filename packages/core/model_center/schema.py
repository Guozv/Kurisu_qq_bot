"""Additive model configuration, policy history and content-free request records."""


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS model_routes(
        bot INTEGER NOT NULL, scope TEXT NOT NULL, task TEXT NOT NULL,
        config TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(bot,scope,task)) WITHOUT ROWID""")
    c.execute("""CREATE TABLE IF NOT EXISTS model_changes(
        revision INTEGER PRIMARY KEY AUTOINCREMENT, bot INTEGER NOT NULL,
        operation TEXT NOT NULL, changed_at REAL NOT NULL, changes TEXT NOT NULL,
        UNIQUE(bot,operation))""")
    c.execute("""CREATE INDEX IF NOT EXISTS model_history ON model_changes(bot, revision)""")
    c.execute("""CREATE TABLE IF NOT EXISTS model_calls(
        bot INTEGER NOT NULL, at REAL NOT NULL, task TEXT NOT NULL,
        scope TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
        outcome TEXT NOT NULL, fallback INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL,
        first_ms INTEGER, input INTEGER, output INTEGER, revision INTEGER NOT NULL DEFAULT 0)""")
    c.execute("CREATE INDEX IF NOT EXISTS model_calls_time ON model_calls(bot, at)")
    c.execute("""CREATE TABLE IF NOT EXISTS model_reservations(
        id TEXT PRIMARY KEY, provider TEXT NOT NULL, started REAL NOT NULL,
        active_until REAL NOT NULL) WITHOUT ROWID""")
    c.execute("CREATE INDEX IF NOT EXISTS model_reserved ON model_reservations(provider,started)")
