# Endpoint Controller P0 acceptance evidence

Base pin: see `upstream-dstack-base.txt`.
Branch: `feature/per-container-endpoints` (uncommitted until user reviews).

## Feature flag

- Off by default (`DSTACK_SERVER_ENDPOINTS_ENABLED` unset) → upstream-compatible service URLs.
- On → `endpoints:` YAML + controller APIs + reconciler.

## Automated checks

```bash
pytest src/tests/endpoint_controller -q
```

Coverage includes:

| ID (plan §23) | Test |
|---------------|------|
| Unique hostname | `test_generate_hostname_*`, allocate creates unique slots |
| Survive restart | `preserve_on_restart` + `recover_endpoint_route` (route_revision bump) |
| Safe release/reuse | drain → remove → quarantine → available |
| Generation fencing | `test_gateway_fencing.py`, `test_concurrent_and_stale.py` |
| Zero DNS on deploy | `test_dns_write_count_zero_over_synthetic_allocate_release` |
| Gateway ACK before ACTIVE | reconciler `mark_active_after_acks` |
| No arbitrary targets | `target_resolver` requires run_id/job_id |
| Cloudflare bootstrap only | `test_cloudflare_bootstrap.py` |

## Manual / fleet validation

Follow `docs/endpoint-poc/VALIDATION.md` and `examples/endpoint-whoami.dstack.yml`.

## Ops

- Cloudflare: `docs/CLOUDFLARE_ENDPOINT_OPS.md`
- Traefik local PoC: `docs/endpoint-poc/`
- Design: `docs/Dstack_Endpoint_Controller_Cloudflare.md`
