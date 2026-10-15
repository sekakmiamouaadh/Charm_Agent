# Production release — 13 October 2026

Update, 15 October 2026: persistent learned home skills and autonomous tool
selection are deployed at `50b0731b890f83bf5a74be886356475dbab812bd`. See
[Learned home skills](learned-home-skills.md) for the current release, guarded TV
rule repair, validation and iPhone version 0.2.44 (45). The earlier
[Home Assistant feedback](home-assistant-feedback.md) release is retained below. The original cutover record follows.

The independent agent is deployed on the existing Oracle server alongside the website.

- Deployed source: `6f48443bc84007979a61022a50729f6398e7cac0`.
- Image: `charm-agent:oracle-6f48443`; image ID `sha256:b71ab4bfd3b02ca9eb3a0b8577bab531f1d9fdcfa216fdd9bff523cce8c90a08`.
- Source archive SHA-256: `8667e231d91f293f3a7a14f09a0df2a48e8fe3255c010e8516a7e96bd457eaeb`.
- Public health: `https://charmtechnology.net/api/v1/agent/health/`, reporting the deployed source revision.
- Agent source release: `/home/ubuntu/charm-agent-prod/releases/6f48443bc84007979a61022a50729f6398e7cac0`; `charm-agent-prod/current` points there.
- Website source release remains `2598e89777bf-oracle`; its web, email worker, database and media containers were preserved.

## Verified rollout

The existing backup service created `charm-20261013T050723Z-db.dump` and its upload/environment archive on the server. Both checksums passed; the upload archive had 24 entries. No backup, private environment or user data was downloaded into this repository.

The database backup was restored into a disposable server-side database. New code confirmed consistent migration history, **zero pending migration operations**, preserved SMTP, and authenticated/anonymous access for both old and new agent API prefixes. Private page assets loaded. The disposable database was removed after verification. Production itself required **no schema migration**.

Before/after counts were **10 accounts and 1,086 durable memory events**. Counts were unchanged during rollout. The same production PostgreSQL database, private-upload mount, account/session secrets and Hindsight service/banks are reused. Existing pairing credentials were not rotated.

The old voice, automation, memory and learning workers were stopped; the new four workers and API container became healthy. Caddy validated and reloaded the new agent routes while keeping website/account/media routes on the original services. All five new containers were healthy, and memory/learning heartbeat checks passed. The old four workers remain stopped to avoid duplicate processors; future website maintenance must not start them again.

Public English/Arabic homepage, login and privacy checks returned 200. All **35 referenced legacy website static assets** returned 200 after the agent-first/fallback routing change. Unauthenticated usage/debug endpoints returned 404, preserving private access. HTTPS public health returned the expected source revision. The configured public site origin remains `https://charmtechnology.net`.

Backend regression verification before deployment: **917 tests passed in 29.504 seconds**. Migration source operations matched all 32 production migration files after normalizing line endings. Production image build and static-manifest packaging succeeded. Django deployment checks reported only HSTS subdomain/preload recommendations; these were not enabled because unrelated subdomain policies should not be changed during this rollout.

No new native iOS binary was built or installed. The existing phone app continues using the same account and agent URLs. No real home-device commands or paid live voice calls were run during rollout, so this is not a new microphone-to-speaker latency benchmark. See `timing.md` for the measured scheduler improvements and their scope.

## Rollback

The previous Caddy snippet is retained privately at `/home/ubuntu/charm-agent-prod/caddy-before-6f48443.caddy`. Stop the new four workers, restart the old four workers from the website's original Oracle Compose project, restore that snippet and reload Caddy. Website services and the database were not moved. Keep the pre-cutover backup and both source/image releases.

Deployment configuration and instructions are in `deploy/oracle/`. Source pushes do not deploy automatically. Later documentation commits can differ from the live code revision without changing the image.
