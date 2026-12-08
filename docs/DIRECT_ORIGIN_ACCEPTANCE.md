# Direct-Origin P0 — HTTP Acceptance Suite

Derived from Design.md §23 (HTTP subset) + control-plane-offline (FR-030).

## Preconditions

- [ ] Postgres up; `DSTACK_DIRECT_ORIGINS_ENABLED=1`
- [ ] CF zone/token set; Origin CA on host; Caddy + `dstack-host-agent` running
- [ ] E2E (or cloud) VM in fleet; `gateway: false` + `direct_endpoints.enabled`

## Cases

| ID | Case | Expect |
|----|------|--------|
| A1 | `dstack apply` service with `direct_endpoints` | Hostname reserved; URL in service options |
| A2 | Replica registered | Host route present; exact DNS A → VM IP; state ACTIVE |
| A3 | `curl -fsS https://<hostname>/` | 200 from app |
| A4 | Unknown Host on :443 | Rejected (no default backend) |
| A5 | Soft limit 150 | Allocate fails with clear error at/above limit |
| A6 | Stop dstack server | A3 still works (offline control plane) |
| A7 | Restart host-agent | Routes re-applied from `/var/lib/dstack-host-agent/routes.json` |
| A8 | Job stop / run stop | Route+DNS removed; quarantine then AVAILABLE |
| A9 | 3 consecutive public health fails | State RECOVERING; hostname **not** released |
| A10 | Transfer / re-bind new machine | Hostname preserved; DNS IP updated |
| A11 | Mutual exclusion | YAML with both `endpoints` + `direct_endpoints` rejected |
| A12 | SQLite | allocate/bind API returns Direct-Origin requires PostgreSQL |

## Automated unit coverage

```bash
uv run pytest src/tests/direct_endpoints/ -q
```

Covers hostname generation, SQLite reject, generation fencing, host-before-DNS activation order, CF upsert by record id, host-agent stale fencing, config mutex, generate_configs block.
