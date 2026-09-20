# Monitoring investigation — 20 September 2026

Live read-only checks of `https://monitoring.sebmendez.dev` and the mini PC found:

- Grafana responds with HTTP 200. `/api/health` reports database `ok`.
- Prometheus, Grafana, and node-exporter containers are running.
- Prometheus cannot scrape system metrics: `192.168.1.45:9100` returns “no route to host”. This is the old Wi-Fi address.
- The observability Docker network gateway is `172.20.0.1`. Fetching `http://172.20.0.1:9100/metrics` from inside Prometheus succeeds.
- The cAdvisor target fails DNS resolution. Monitoring repository commit `89c3bb1` deliberately removed cAdvisor and its dashboards, but left its scrape target behind.
- The gym API, PostgreSQL exporter, and Prometheus itself report healthy scrape targets.

## Prepared repair (not applied)

In `/home/trota/Documents/observability-dashboard/prometheus/prometheus.yml`:

1. Replace `192.168.1.45:9100` with the verified network gateway `172.20.0.1:9100`.
2. Remove the `cadvisor` scrape job, which refers to the deliberately retired service.
3. Validate with `docker exec prometheus promtool check config /etc/prometheus/prometheus.yml`.
4. Reload with `curl -fsS -X POST http://localhost:9090/-/reload`.
5. After the next scrape interval, verify every remaining target in `/api/v1/targets` is `up`.

Back up the file first; restore the backup and reload if validation or verification fails. The gateway avoids dependence on the mini PC's LAN address, but must be revisited if the Docker network is recreated with a different subnet.

Automatic approval review blocked applying these shared-service changes because the user asked for investigation without explicitly authorizing the repair. No remote configuration was changed. The existing modification to `grafana/grafana.ini` was left untouched.

These checks explain missing system metrics. They do not establish a browser-specific Grafana loading or login failure.
