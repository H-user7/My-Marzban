# Scaling notes

First written 2026-12-09, updated 2026-12-16 after the `perf/scale-to-50k` branch.
Capacities are estimates from reading the code, not load-test results.

Target: ~50k active users on one panel, MySQL in production.

## Current estimate

| State | Active users |
|---|---|
| Stock code | ~20–30k |
| + production settings (below) | ~35–40k |
| + `perf/scale-to-50k` branch | **~70–90k** |

Where in that range depends mostly on how many users are online at once (usage recording cost) and the node count.

## Done (`perf/scale-to-50k`)

| Commit | Change | Trade-off |
|---|---|---|
| `ea3d6b5` | Indexes `users(status, expire)` and `node_user_usages(user_id, created_at)`; daily job deletes `node_user_usages` older than **90 days** | Per-user usage history (admin usage-by-date screen) is empty past 90 days. Totals unaffected. |
| `c275cfc` | Review job loads only active users that are limited, expired, or (with webhooks) near a reminder threshold, instead of every active user | None intended |
| `7aa1499` | Node connected/started checks run off the caller; health check probes nodes in parallel and builds the user config once | Two quick changes to the same user may reach a node out of order (was already possible) |
| `ac9bc62` | Usage recording default 10s → **60s**; admin lookup reads only users with traffic | Over-limit users cut off up to ~90s late (~1.1 GB at 100 Mbps); up to 60s of a node's traffic uncounted if its Xray restarts |
| `f5b55a3` | 4-worker pool per node for user changes | Bursts queue instead of overloading a node and getting silently skipped |

Effect on the VPN app (`../vpn`): renewals compute `data_limit = used_traffic + new data` from a value up to 60s old, so a
user downloading during purchase can lose a little of the new plan. Nothing else in the app depends on the changed behaviour.

## Production settings (not in the repo)

Panel `.env`:

```env
JOB_REVIEW_USERS_INTERVAL=30
JOB_RECORD_USER_USAGES_INTERVAL=60   # or remove: 60 is now the default
JOB_RECORD_NODE_USAGES_INTERVAL=60
SQLALCHEMY_POOL_SIZE=20
SQLIALCHEMY_MAX_OVERFLOW=30          # sic, Marzban's spelling
```

MySQL `my.cnf`: `innodb_buffer_pool_size` 50–70% of RAM on a dedicated DB server (25–40% if shared with the panel),
`max_connections = 200`.

Keep user traffic on nodes, not the panel server.

## Before deploying the branch

- Back up `node_user_usages` if history older than 90 days matters: the first cleanup runs ~5 min after startup.
- On staging: one purchase, one user going over their limit (becomes `limited` within ~90s), one node restart.
- Panel server timezone should be UTC (Docker default): the review job compares naive UTC times (pre-existing).

## Not done

| Item | Why skipped / when |
|---|---|
| Load test with ~80k fake users | Should be done before trusting any number here |
| Cache `/sub/...` in nginx | The VPN app serves config links itself; users don't hit `/sub` |
| Scheduler in its own process, several API workers | Needed past ~80–90k; API and jobs share one Python process (GIL) |
| Incremental node sync on reconnect | Reconnects push the full config with every active user; gets heavy past ~50k |
| Batch per-user usage writes | Next bottleneck: one `UPDATE` per user with traffic each run |

Past ~100k on one panel, prefer several panels (the app already routes users per panel) over more panel code changes.
Every node gets every active user, so ~1M users on one panel is not realistic with this design.
