import type { D1Migration } from "@cloudflare/vitest-pool-workers";
import { applyD1Migrations } from "cloudflare:test";
import { env } from "cloudflare:workers";

const e = env as unknown as { DB: D1Database; TEST_MIGRATIONS: D1Migration[] };
await applyD1Migrations(e.DB, e.TEST_MIGRATIONS);

// The migration seeds shadow mode. Every test file starts live so the write routes work;
// shadow-import.test.ts and the two seed checks switch the mode themselves.
await e.DB.prepare(`UPDATE meta SET value = 'live' WHERE "key" = 'mode'`).run();
