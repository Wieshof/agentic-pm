# Running agent-pm on a server

🇬🇧 English · 🇩🇪 [Deutsch](de/deploy.md)

One server runs everything: the agent, a local language model, Signal, and HTTPS for approval links. People reach the agent by **email** and **Signal**. The files are in [`deploy/`](../deploy/):

| File | What it is |
|------|------------|
| `compose.yaml` | The four containers: `agent`, `ollama` (the model), `signal` (signal-cli) and `caddy` (HTTPS) |
| `compose.no-model.yaml` | Optional: the same stack without `ollama`, for a [small server](#small-server-without-a-model) |
| `Dockerfile` | The agent image |
| `Caddyfile` | HTTPS; forwards only approval pages, webhooks and the health check |
| `.env.example` | Template for the secrets: email, Signal number, signing key, tracker token |
| `team.example.yaml` | Template for `team.yaml`, already pointing at the model container |

> **Status:** these files are checked by the test suite (valid team.yaml, only Caddy published), but the full stack hasn't been started on a real server yet. If you're the first, please tell us how it went ([open an issue](https://github.com/Wieshof/agentic-pm/issues)).

## 1. The server

A rented VPS or a machine of your own, running Linux (e.g. Ubuntu 24.04). No GPU is needed: the model only writes short texts a few times a day, and 15–60 seconds per call is fine.

| | Minimum | Comfortable |
|---|---|---|
| CPU | 4 vCPU, **dedicated** if your host offers it | 8 vCPU dedicated |
| Memory | 16 GB | 32 GB |
| Disk | 80 GB SSD | 160 GB SSD |
| Model | ~8B parameters, 4-bit | ~12–14B |

Where the memory goes: about 6 GB for an 8B model, 0.5 GB for Signal, 0.3 GB for the agent, about 1 GB for the system. With 8 GB nothing is left over. Shared vCPUs work, but other customers' load makes the model slower at unpredictable times.

If your host offers an "AI-managed server" or a similar remote assistant, turn it off: this machine holds your team's messages and the Signal account's keys.

### Small server without a model

The model needs most of the memory, so it also sets most of the price. Without it, a server with **2 vCPU, 4 GB of memory and 40 GB of disk** is enough, and you can add the model later. Turn it off with one line in `deploy/.env`:

```bash
COMPOSE_FILE=compose.yaml:compose.no-model.yaml
```

Docker Compose then leaves out `ollama` and starts the agent with `--no-llm`. The `llm:` part of `team.yaml` is ignored and can stay as it is.

| | Without the model |
|---|---|
| Briefs, risk warnings, questions about missing details, "Friday" → "yes" → changed, approvals, weekly digest | Work the same |
| Summary at the top of an email brief | Left out |
| "Here's how I fixed it" | Saved word for word as a note, not as a structured how-to |
| "Could you also add …" | Saved as a note. It isn't recognised as extra work, so the leads aren't told and no change request is made |
| "Thanks!" by email or chat | Also saved as a note |
| `/plan <goal>` | Gives an outline to fill in, not a drafted plan |
| "We agreed to go with provider B" in a reply | Saved as a note, not recorded as a decision. `/decision …` still records one |
| Meeting notes (`/notes`) | Only lines marked `Decision: …` or `Action: Sam: … by Friday` are picked up, not free text ([format](records.md#decisions-and-meetings)) |

**Adding the model later:** resize the server to at least 16 GB, put a `#` in front of the `COMPOSE_FILE` line, then:

```bash
docker compose up -d
docker compose exec ollama ollama pull gemma4
```

**Turning the model off on a running server:** run `docker compose down` *before* you change the line, then `docker compose up -d`. Otherwise the old `ollama` container keeps running. Your data stays; it lives in volumes.

## 2. What you need besides the server

- **A domain name** for the server, e.g. `pm.example.org`, with a DNS `A` record pointing at its IP address. Leads open approval links there.
- **A mailbox for the agent**, e.g. `pm@example.org`, with IMAP and SMTP access. It must support **plus addresses** (`pm+142@example.org`), because that's how replies find their task. Most providers do (Fastmail, mailbox.org, Google Workspace, …). You don't run a mail server: the agent signs in like an email app. Sending uses STARTTLS on port 587.
- **A phone number for the agent's Signal account** that can receive one SMS or call for registration. Use a dedicated number, not someone's personal one.
- **Your tracker's credentials**, e.g. a GitHub token ([trackers](trackers.md)).

## 3. Install

On the server:

```bash
# Docker with the compose plugin: https://docs.docker.com/engine/install/
sudo ufw allow OpenSSH && sudo ufw allow 80,443/tcp && sudo ufw allow 443/udp && sudo ufw enable

git clone https://github.com/Wieshof/agentic-pm && cd agentic-pm/deploy
cp .env.example .env && chmod 600 .env
cp team.example.yaml team.yaml
mkdir -p secrets
```

Fill in `.env`: the domain, a signing key (`openssl rand -hex 32`), the mailbox, the Signal number and your tracker token. Then describe your team in `team.yaml` ([getting started](getting-started.md), [chat](chat.md)). Keep `llm.base_url: http://ollama:11434/v1`; inside the stack, the model server is called `ollama`. Set `control_plane_url` to `https://` plus your domain.

If your tracker needs a key file, put it into `deploy/secrets/` and make it readable for the agent's user inside the container (uid 10001) only:

```bash
sudo chown 10001 secrets/* && sudo chmod 400 secrets/*
```

Start everything:

```bash
docker compose up -d --build
docker compose exec ollama ollama pull gemma4     # skip this without a model
```

Caddy gets the HTTPS certificate on its own within a minute. `curl https://pm.example.org/healthz` should answer `{"ok":true}`.

## 4. Register the agent's Signal number

The Signal API listens on the server itself only (`127.0.0.1:8080`), so run these over SSH on the server. Signal asks for a captcha first: open [signalcaptchas.org/registration/generate.html](https://signalcaptchas.org/registration/generate.html) in your browser, solve it, and copy the `signalcaptcha://…` link it gives you.

```bash
NUMBER=+430000000000          # the agent's number, as in .env
curl -X POST "http://127.0.0.1:8080/v1/register/$NUMBER" \
  -H 'Content-Type: application/json' -d '{"captcha": "signalcaptcha://…"}'
# The code arrives by SMS. For a landline, add "use_voice": true to get a call.
curl -X POST "http://127.0.0.1:8080/v1/register/$NUMBER/verify/123456"
curl -X PUT "http://127.0.0.1:8080/v1/profiles/$NUMBER" \
  -H 'Content-Type: application/json' -d '{"name": "agent-pm"}'
```

If these endpoints have changed, the [signal-cli-rest-api documentation](https://github.com/bbernhard/signal-cli-rest-api) has the current ones. Everyone then writes to the agent's number in a **one-to-one chat**. Group chats are ignored, and each person must let contacts see their phone number ([chat](chat.md#set-up-signal)).

## 5. Check before the team uses it

```bash
docker compose exec agent agent-pm validate
docker compose exec agent agent-pm brief --person alex --llm      # a brief, printed
docker compose exec agent agent-pm run --once briefs --dry-run   # all briefs, printed, nothing sent
docker compose exec agent agent-pm eval --model gemma4 --base-url http://ollama:11434/v1
docker compose exec agent agent-pm eval --suite knowledge --model gemma4 --base-url http://ollama:11434/v1
```

Without a model, skip the two evals, leave out `--llm`, and add `--no-llm` to the `run` line.

The two evals show whether the model passes the checks, and how long it takes on this CPU. If it's too slow, pull a smaller model and change `llm.model`.

When everything looks right, tell the team what the agent does with their data, in their own language ([people data](people-data.md)):

```bash
docker compose exec agent agent-pm onboarding --all --send
```

## 6. Day to day

| Task | Command |
|------|---------|
| Watch what the agent does | `docker compose logs -f agent` |
| Change `team.yaml` | edit it, then `docker compose restart agent` |
| Update agent-pm | `git pull && docker compose up -d --build` |
| Update the other containers | `docker compose pull && docker compose up -d` |
| Switch the model | `docker compose exec ollama ollama pull <model>`, set `llm.model`, restart the agent |

**Back up** `deploy/.env`, `deploy/team.yaml`, `deploy/secrets/` and the `signal` volume:

```bash
docker run --rm -v agent-pm_signal:/data -v "$PWD":/backup alpine tar czf /backup/signal-backup.tgz -C /data .
```

The `signal` volume holds the Signal account's keys. Without it you have to register the number again, and everyone sees a "safety number changed" notice. Keep the backup as private as `.env`. The model (`ollama` volume) can always be downloaded again.

## What is reachable from where

| Part | From the internet | Notes |
|------|-------------------|-------|
| Caddy | ports 80 and 443 | Forwards only `/approve`, `/webhooks/…` and `/healthz` to the agent; everything else gets 404 |
| agent | no | Reaches out to your mailbox, your tracker and the other containers |
| ollama | no | The model never leaves the server; only the agent talks to it |
| signal | no | `127.0.0.1:8080` on the server only, because the API has no login |

Approval links are signed, expire after 72 hours and are bound to one approver ([running](running.md#3-security-model)). Caddy sends `Referrer-Policy: no-referrer`, so they aren't passed on to other sites.
