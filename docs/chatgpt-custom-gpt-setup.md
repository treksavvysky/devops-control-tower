# Setting Up a Custom GPT with DevOps Control Tower

This guide walks through creating a ChatGPT custom GPT that can submit and track tasks in your DevOps Control Tower (DCT) instance.

## Prerequisites

- A running DCT instance accessible over HTTPS on a public domain (e.g. `https://api.yourdomain.com`)
- A ChatGPT Plus or Enterprise account (custom GPTs require a paid plan)

## 1. Configure the DCT Server

Set these environment variables on your DCT deployment:

```bash
# The key ChatGPT will use, under its own identity. Generate one with:
#   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
DCT_AGENT_KEYS={"ChatGPT@openai": "your-generated-secret-key"}

# The public HTTPS URL where your DCT API is reachable
DCT_API_BASE_URL=https://api.yourdomain.com
```

Both go in your `.env` file or however you inject env vars in production.

Add the entry to any keys already there. Every endpoint needs a key, except health checks, the version and the API schemas. Tasks ChatGPT submits are recorded as requested by the identity you give it here. The older shared `DCT_API_KEY` can only read, so `enqueueTask` refuses it.

## 2. Verify the OpenAPI Spec

DCT serves a ChatGPT-compatible OpenAPI spec at `/openapi-gpt.json`. Verify it's working:

```bash
curl https://api.yourdomain.com/openapi-gpt.json | python3 -m json.tool
```

You should see a JSON document with:
- `info.title`: "DevOps Control Tower - Task API"
- `servers[0].url`: your `DCT_API_BASE_URL` (or the `?server=` override if provided)
- `paths`: only `/tasks/enqueue`, `/tasks`, `/tasks/{task_id}`
- `components.securitySchemes.BearerAuth`

## 3. Create the Custom GPT

1. Go to [https://chatgpt.com/gpts/editor](https://chatgpt.com/gpts/editor)
2. Click **Create a GPT**

### Name and Description

- **Name**: DevOps Control Tower (or whatever you prefer)
- **Description**: Submit and track development tasks via DCT

### Instructions

Copy the contents of [`docs/gpt-actions-instructions.md`](gpt-actions-instructions.md) into the **Instructions** field. This tells the GPT what actions are available, what fields are required, and how to behave.

### Actions

1. Click **Create new action**
2. Under **Authentication**, select:
   - **Authentication type**: API Key
   - **Auth Type**: Bearer
   - **API Key**: paste the key you generated for ChatGPT
3. Under **Schema**, click **Import from URL** and enter:
   ```
   https://api.yourdomain.com/openapi-gpt.json?server=https://api.yourdomain.com
   ```
   The `?server=` parameter sets the server URL inside the spec, ensuring ChatGPT
   sends requests to the correct host. This overrides the `DCT_API_BASE_URL` env var.
   You can also omit it if `DCT_API_BASE_URL` is already set correctly on the server.

   Alternatively, copy the JSON from that URL and paste it into the schema editor.
4. You should see three actions detected:
   - `enqueueTask` - Submit a task for execution
   - `listTasks` - List tasks with filters
   - `getTask` - Get a task by ID
5. Click **Test** on any action to verify connectivity

### Privacy Policy

If publishing the GPT publicly, you'll need a privacy policy URL. For internal/private use this can be skipped.

## 4. Test the GPT

Open a conversation with your new GPT and try:

> "List all queued tasks"

The GPT should call `listTasks` and show results. Then try:

> "Submit a code_change task for testorg/my-repo to add a healthcheck endpoint"

The GPT should confirm the details with you, then call `enqueueTask`.

## 5. Using a Tunnel for Local Development

If you want to test against a local DCT instance without deploying, use a tunnel:

```bash
# Start DCT locally
python -m devops_control_tower.main

# In another terminal, expose it via ngrok
ngrok http 8000
```

Then import the schema in the GPT editor using the `?server=` parameter:

```
https://abc123.ngrok-free.app/openapi-gpt.json?server=https://abc123.ngrok-free.app
```

This avoids needing to set `DCT_API_BASE_URL` on the server — the query parameter injects the correct server URL directly into the spec.

Note: ngrok URLs change each time you restart the tunnel (unless you have a paid ngrok plan with a fixed domain), so you'll need to re-import the schema in the GPT editor.

## Reference

| Resource | Location |
|----------|----------|
| GPT system prompt / instructions | [`docs/gpt-actions-instructions.md`](gpt-actions-instructions.md) |
| OpenAPI spec endpoint | `GET /openapi-gpt.json[?server=URL]` |
| Authentication | `devops_control_tower/auth.py` |
| Spec builder | `devops_control_tower/gpt_openapi.py` |
| Config settings | `DCT_AGENT_KEYS`, `DCT_API_BASE_URL` in `devops_control_tower/config.py` |
| Tests | `tests/test_gpt_actions.py`, `tests/test_auth.py` |

## Troubleshooting

**GPT says "could not connect" or times out**
- Verify your server is reachable: `curl https://api.yourdomain.com/health`
- Check that port 443 with TLS is configured (ChatGPT requires HTTPS)
- If using ngrok, make sure the tunnel is running

**GPT gets 401 Unauthorized**
- Verify the API key in the GPT action settings matches its entry in `DCT_AGENT_KEYS` exactly
- Check the server log: a malformed `DCT_AGENT_KEYS`, a key under 16 characters, or a key used twice is reported there and ignored
- Make sure auth type is set to "Bearer" (not "Basic" or "Custom")

**GPT gets 403 on enqueueTask**
- It is using the shared `DCT_API_KEY`, which can only read. Give it a key in `DCT_AGENT_KEYS`.

**GPT gets 422 policy violation on enqueueTask**
- The target repo must match `DCT_ALLOWED_REPO_PREFIXES`
- `allow_network` and `allow_secrets` must be `false`
- `time_budget_seconds` must be between 30 and 86400

**Schema import fails**
- Ensure `/openapi-gpt.json` returns valid JSON: `curl -s https://api.yourdomain.com/openapi-gpt.json | python3 -m json.tool`
- ChatGPT requires the schema to be served over HTTPS
