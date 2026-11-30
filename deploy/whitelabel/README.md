# Whitelabel voicemail deployment

The scripts in this directory are the tracked copies of the whitelabel setup scripts. Use `--voicemail-only` on an existing host. The unqualified `setup_everything.sh` restores database dumps and must only be used for a fresh installation.

For a fresh installation, the full dependency script requires `FREESWITCH_PACKAGE_TOKEN`; the full setup script requires `REDIS_PASSWORD` and `SOXUSER_PASSWORD`. Supply them in the shell environment. These values are intentionally absent from Git.

On the whitelabel server, first pull `pbx-whitelable` into `/opt/pbx-whitelable`. Then run:

```bash
bash /opt/pbx-whitelable/deploy/whitelabel/install_dependencies.sh --voicemail-only
bash /opt/pbx-whitelable/deploy/whitelabel/setup_everything.sh --voicemail-only
```

Place readable spoken prompts at `/opt/ivr_audio/system/voicemail_default.wav` and `/opt/ivr_audio/system/voicemail_full.wav`. The setup script creates `voicemail_beep.wav` if absent. Configure the existing `/opt/pbx-whitelable/backend/.env` and the `.env` alongside the running XML-CURL script. If PM2 runs `/opt/t2-kam-whitlable/t_2002.py`, deployment pulls that existing checkout and restarts `fscurl2` without changing its script path. Otherwise the bundled `t_2002.py` deploys to `/opt/pbx_app/t_2002.py`. The voicemail worker runs from `/opt/cdr-whitelable/voicemail_ingester`; the deploy script pulls that repository. On its first run the deploy script creates `/etc/pbx-voicemail-ingester.env` from the worker example and stops. Set the real `FS_ESL_PASSWORD` and `VOICEMAIL_DATABASE_URL` there. The worker must use the same PBX database as the backend and XML-CURL. The ingester runs once under PM2 as `pbx-voicemail:freeswitch` and reads this root-only environment file at startup.

FreeSWITCH retains its existing `-u freeswitch -g freeswitch` command and does not need a restart for voicemail permissions. If voicemail files already exist, change their group to `freeswitch` before starting the worker. Remove the obsolete `VOICEMAIL_SHARED_GID` line from the backend `.env` (the deploy script also removes it). Then run:

```bash
bash /opt/pbx-whitelable/deploy/whitelabel/deploy_code.sh --voicemail-only
pm2 status
pm2 logs voicemail-ingester --lines 50
```

The deployment applies Prisma migrations, regenerates Prisma Client, builds the PBX backend and frontend, updates the running XML-CURL script at its existing supported path, restarts `fscurl` or `fscurl2` and `pbx-backend`, and starts the ingester under PM2. It refuses to deploy if both XML-CURL names exist or the existing process runs a different script. It stops and disables any previous `voicemail-ingester` systemd unit to avoid two copies. It leaves any existing CDR collector, promoter, Redis live-call updater, billing, and WebRTC PM2 definitions intact. It stops if a required migration, build, prompt, or credential is missing.

For older custom greetings whose Audio Library names were not recorded, preview the optional recovery matches after deployment:

```bash
cd /opt/pbx-whitelable/backend
node --env-file=.env scripts/reconcile-voicemail-greetings.js
```

Review the output before rerunning that command with `--apply`. A missing or ambiguous audio source is left unchanged.
