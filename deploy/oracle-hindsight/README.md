# Charm Hindsight on the Oracle server

This deployment is separate from the Oracle server's existing applications.
Hindsight 0.10.1 runs with an embedded persistent PostgreSQL volume, is limited
to 8 GiB RAM and two CPUs, and listens only on the server's loopback interface.
It must not be exposed on a public port. The website's Django containers reach
it through a restricted SSH tunnel from the AWS host.

The AWS host's `charm_private` Docker network currently has gateway
`172.30.40.1`. The tunnel service binds only to that gateway. Its dedicated
SSH key on Oracle is restricted to port forwarding to `127.0.0.1:8888` and
the AWS host's public IP; the Oracle firewall permits SSH from that single IP.
The private production `app.env` has
`HINDSIGHT_URL=http://172.30.40.1:8888`. The URL becomes active when the
pending Django agent release is deployed; do not restart the current site just
to load it. If the Docker network gateway or public IP changes, update the
unit and firewall rule together.

Create `hindsight.env` from the example on the Oracle host with a private
DeepSeek API key. Keep the file mode `0600`; never put it in Git or a release
archive. Start only this compose project, verify `/health` locally, and test
retain and recall with a temporary bank before wiring `HINDSIGHT_URL` in the
website's private `app.env`. Back up the `memory-data` Docker volume before
upgrades and arrange an off-host backup before relying on long-term memory.
Do not use a production customer's bank for a smoke test.

The local development Hindsight instance remains independent and unchanged.
