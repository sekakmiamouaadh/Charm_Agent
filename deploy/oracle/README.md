# Existing Oracle deployment

This profile runs the agent independently beside the existing website. It creates **no database** and reuses the current private environment, PostgreSQL network, private uploads and Hindsight network. The website, account login/email worker and public media remain on their existing containers.

Runtime-only variables (never commit the real private environment):

```sh
export CHARM_AGENT_IMAGE=charm-agent:oracle-<source-commit>
export CHARM_SHARED_ENV_FILE=/home/ubuntu/charm-prod/shared/app.env
export CHARM_SHARED_PRIVATE_DIR=/home/ubuntu/charm-prod/shared/data/private
```

Build from the repository root with `docker build --build-arg CHARM_AGENT_REVISION=<source-commit> -f deploy/Dockerfile -t "$CHARM_AGENT_IMAGE" .`. The Compose file is `deploy/oracle/compose.yaml`. Keep releases immutable under `/home/ubuntu/charm-agent-prod/releases/<source-commit>/` and store the non-secret image selection in its runtime environment file.

Before cutover:

1. Create and verify the existing server-side database/upload backup.
2. Compare migration operations against the active release; line-ending differences are harmless. Restore the backup into a disposable server-side database and run new-code checks there. No migrations should be pending for this release.
3. Start only `agent_backend`, check private loopback port 8481 with the real host/HTTPS headers, validate auth/API routes and SMTP configuration. Do not start a second set of workers against live queues during preflight.
4. Back up `/home/c4devs/app/infrastructure/caddy/conf.d/oracle-charm.caddy`, validate the candidate `charm.caddy` in Caddy's existing global config, and prepare rollback.
5. Stop the old voice, automation, memory and learning workers. Start those four workers from the new profile, then reload the validated proxy snippet. Keep the website's email worker, web service, database and media running.
6. Check `/api/v1/agent/health/` for the deployed source revision, worker heartbeats, private access enforcement, website pages and both agent/legacy static assets.

The Caddy snippet sends existing `/design-preview/charm/` and new `/api/v1/agent/` paths (including Arabic) to the new agent. Static requests try the agent then fall back to the website on a 404, preserving old hashed website assets. Account routes still reach the website; shared Django account/session contracts allow the agent to recognize those sessions. The email worker remains with the website, so it is not duplicated here.

Rollback: restore the previous Caddy snippet and reload it; stop the new four workers; restart the old four workers using the original `charm` Compose project. The website and database were never moved. This release changes no migration operations, so no destructive schema rollback is needed. Keep previous images/source releases and the pre-cutover backup.

Do not place `app.env`, `db.env`, uploads or database dumps in Git or build context. `docs/production-release.md` records the actual rollout and verification when completed.
