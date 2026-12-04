# Deployment examples (env templates)

Fill env under **this repo (`dstack/`)**. Scripts that apply fleets still live in `../e2e/` (sibling of `dstack/` in `global_orc`) but they **source** these files.

## Server env

```bash
cd ..   # dstack/
cp .env.example .env
# edit .env — DSTACK_TOKEN, optional Cloudflare keys
```

Cloudflare / Endpoint Controller keys (empty until you paste):

- `DSTACK_SERVER_ENDPOINTS_ENABLED`
- `DSTACK_ENDPOINT_DOMAIN`
- `DSTACK_CF_ZONE_ID`
- `DSTACK_CF_API_TOKEN`

See [`../docs/CLOUDFLARE_ENDPOINT_OPS.md`](../docs/CLOUDFLARE_ENDPOINT_OPS.md).

## E2E SSH env

```bash
cp e2e.env.example e2e.env
# edit e2e.env — E2E_IP, E2E_USER, E2E_PEM, E2E_CPU_ARCH, E2E_REPLICAS
```

PEM stays under `global_orc/e2e/e2e.pem` by default (`E2E_PEM` path).

Then from `global_orc/e2e/`:

```bash
./generate_configs.sh
./prepare_node.sh
# (dstack server running with: cd ../dstack && set -a && source .env && set +a && uv run dstack server)
./apply_and_test.sh
```

## Service YAML examples

- Endpoint Controller whoami: [`../examples/endpoint-whoami.dstack.yml`](../examples/endpoint-whoami.dstack.yml)
- Generated E2E fleet/service YAML: written by `e2e/generate_configs.sh` into `global_orc/e2e/`
