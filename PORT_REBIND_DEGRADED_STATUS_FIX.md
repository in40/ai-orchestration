# Port collision guard: honest `degraded` status and automatic port rebind

## The incident

`flux2-image-studio` was published on host port `:5001`. A **foreign** process
(not a pipeline container) grabbed `:5001`. The operator pressed
«Перезапустить продукт»: `docker restart` could not bind the port, so the
container came up **without `PortBindings`** (`NetworkSettings.Ports` empty),
the nginx alias on `:3080` started serving the stranger's 404, and the UI kept
showing `running`. The manual fix was: recreate the container on `:5010`,
rewrite the nginx alias and `products.deploy_port`.

## What was implemented

### 1. `port_free(port, ignore=())` — `it_lead_mcp_server/utils/product_deploy.py`

A port is free only when **both** hold:

- nothing accepts TCP on `127.0.0.1:port` (`port_is_listening` socket probe), and
- no running docker container publishes it (`docker ps --format {{.Names}}\t{{.Ports}}`,
  via `docker_published_ports()`).

`ignore=[container]` excludes the product's own container, which legitimately
holds its port while being restarted. It is checked **before** `docker start`
/ `docker run` of a product.

### 2. PORT_POOL and rebind on start/restart

- `port_pool()` parses `PORT_POOL` (`5010-5099` default, also `5010,5020-5030`).
- `pick_free_port(current, ignore, exclude)` returns the port nearest to
  `current` inside the pool. `exclude` is what makes a forced move actually
  move: the product's own container makes its current port look free through
  `ignore`, so without `exclude` «Переехать на свободный порт» would pick the
  very port it is leaving.
- `rebind_product_port(conn, product_id, log_activity=None, force=False)`:
  if the saved `products.deploy_port` is occupied (or `force=True`), it reads
  the image and `PortBindings`/`ExposedPorts` of the container, then
  `recreate_container_on_port()` does `docker rm -f` + `docker run -d` with the
  **same image**, `-p 127.0.0.1:<new_port>:<container_port>` and the product's
  `--env-file`. Then `products.deploy_port` is updated, the nginx alias is
  regenerated through `apply_alias()`, and a `port_rebound` activity event is
  written with `old -> new` in its detail.
- If the whole pool is occupied the call fails with plain text naming the pool
  and `PORT_POOL`; the container is left untouched.
- `control_product_runtime(conn, product_id, action, force_new_port=False)`
  routes `start`/`restart` through the rebind whenever the saved port is not
  free, so the incident cannot be reproduced from the UI any more.

### 3. Honest runtime status

`runtime_status()` reports `running` only when docker says running **and** the
container has a non-empty `PortBindings` **and** the host port answers TCP.
Otherwise `degraded`, with `degraded_reason()` explaining «порт не привязан»
vs «порт не отвечает». `get_product_runtime()` and `list_product_runtimes()`
carry `status` + `reason`.

### 4. UI and endpoints

- `web-ui/backend/main.py` — `POST /api/products/{pid}/runtime/{action}`
  accepts an optional body `{"force_new_port": true}` and forwards it to the
  IT Lead tool (the flag is omitted for a plain start).
- `it_lead_mcp_server/handlers/human_interface_handlers.py` — the
  `control_product_runtime` tool schema declares `force_new_port` and the
  dispatcher passes it down (it used to be dropped silently).
- `web-ui/frontend/src/components/Deployments.jsx` — `degraded` renders a
  warning chip with the reason in its `title`, stop/restart stay available
  (the incident *was* a restart of a degraded product), and a
  «Переехать на свободный порт» button calls the same `start` endpoint with
  `force_new_port=true`.

## Tests

`it-lead-mcp-server/tests/test_product_runtime.py` (docker CLI and the socket
probe fully mocked):

- `test_port_free_checks_socket_and_docker` — socket and docker claims, each
  alone makes the port busy; own container can be ignored.
- `test_rebind_moves_container_to_next_free_port` — acceptance (1): next free
  port chosen, container recreated with the same image and `--env-file`,
  `products.deploy_port` updated, `port_rebound` recorded.
- `test_rebind_keeps_port_when_it_is_free` — no conflict, no move.
- `test_rebind_whole_pool_busy_is_a_plain_text_error` — acceptance (3).
- `test_running_without_port_bindings_is_degraded` /
  `test_running_with_unanswered_port_is_degraded` — acceptance (2).
- `test_control_runtime_rebinds_on_start_when_port_taken`,
  `test_control_runtime_force_new_port` — the restart button path.
- `test_control_runtime_endpoint_forwards_force_new_port`,
  `test_mcp_tool_forwards_force_new_port` — endpoint → tool → util plumbing.
- `test_port_pool_parsing` — `PORT_POOL` formats and the `5010-5099` default.

Run:

```
python -m pytest it-lead-mcp-server/tests -q
cd it-lead-mcp-server/web-ui/frontend && npm ci && npm run build
```
