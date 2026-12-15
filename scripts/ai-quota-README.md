# ai-quota.py — read-only subscription quota report

`scripts/ai-quota.py` reports normalized subscription quota for **OpenCode Go**,
**Codex** and **Antigravity** so coding agents can decide which provider to use.
Python 3.12, standard library only. It never runs inference, never spends or
redeems credits, never reads provider auth files and withholds raw provider error messages.

## Commands

Run these examples from the Strategist checkout with Python 3.12. The utility uses the current Windows user’s cache and Credential Manager. Older machine-wide cache files are left untouched.

```powershell
# All three providers, compact JSON (default)
python scripts/ai-quota.py

# Human-readable
python scripts/ai-quota.py --pretty

# One provider (opencode_go | codex | antigravity; aliases: opencode, agy)
python scripts/ai-quota.py --provider codex --pretty

# Ignore the 5-minute cache
python scripts/ai-quota.py --refresh

# One-time interactive credential setup (asks twice, input hidden)
python scripts/ai-quota.py --setup-opencode
```

`--setup-opencode` stores the key in **Windows Credential Manager** under the
generic target `AIQuota/OpenCodeGo` (current user, local machine persistence).
The key is typed at the hidden prompt, never passed on the command line and
never written to the quota cache. To remove or rotate it, rerun `--setup-opencode`
(overwrites) or delete `AIQuota/OpenCodeGo` in the Windows Credential Manager UI.

Exit codes: `0` at least one provider produced usable data (live, cached or
stale), `3` every requested provider is unavailable, `2` invalid arguments.

## Output

```json
{
  "schema": "ai-quota/1",
  "generated_at": "2026-12-10T22:50:59Z",
  "providers": {
    "codex": {
      "state": "live",              // live | cached | stale | unavailable
      "fresh": true,                // served within the 5-minute TTL
      "stale": false,               // cache reused after a failed refresh
      "retrieved_at": "2026-12-10T22:50:55Z",
      "age_seconds": 4,
      "error": null,                // sanitized {type, detail} when retrieval failed
      "pools": [
        {
          "pool": "codex",
          "label": "Codex",
          "status": "exhausted",    // unknown | available | restricted | exhausted
          "remaining_percent": 0,   // tightest window; null when unknown
          "quota_windows": [
            {
              "window": "secondary",
              "window_label": "7d",
              "window_duration_mins": 10080,
              "remaining_percent": 0,
              "reset_at": "2026-12-12T08:37:29Z",
              "reset_at_passed": false,
              "status": "exhausted"
            }
          ],
          "restrictions": ["rate_limit_reached", "ordinary_usage_disallowed"],
          "provider_reported": {
            "plan_type": "plus",
            "ordinary_usage_allowed": false,
            "spend_control_reached": false,
            "rate_limit_reached_type": "rate_limit_reached"
          }
        }
      ]
    }
  },
  "caveats": ["..."]
}
```

Status rules:

- `exhausted` — a quota window is at 0 % remaining, or the backend reports a
  limit-reached state (`rate_limit_reached`, workspace usage limits).
- `restricted` — the backend withholds ordinary usage (`ordinaryUsageAllowed`
  false, `spendControlReached` true, credit depletion, non-`ok` provider status)
  even though percentages may still look available. Backend restrictions
  override percentage arithmetic.
- `available` — provider-reported quota above zero with no restriction.
- `unknown` — no usable evidence. Failed retrieval and stale cache are always
  `unknown`; they are never reported as available or exhausted.
- `remaining_percent` per pool is the smallest remaining window, i.e. the
  binding constraint.
- `reset_at_passed` is informational only. A past reset timestamp is **not**
  treated as a refresh; availability always comes from the provider report.
- For stale cache entries, pool/window statuses become `unknown`, numeric
  remaining values are nulled, and `last_observed_status` /
  `last_observed_remaining_percent` preserve the old snapshot under `stale: true`.

Invalid percentages and fractions are rejected. A missing window observation remains unknown. Strategist also checks the subscription confirmation and requires explicit Codex ordinary-use, spending and credit evidence or the applicable Go window statuses. Antigravity reports allowance fractions. These observations cannot guarantee zero provider spending.

## Provider notes

- **OpenCode Go** — `GET https://opencode.ai/inference/go/v1/usage` with a bearer
  token. `percent` is consumed allowance, normalized as `100 - percent`.
  Redirects are rejected, proxies are bypassed, TLS is verified, and the request
  times out after 15 s. Free hosted models are not covered by this quota and
  remain unknown.
- **Codex** — a private `codex app-server --stdio` child process is started,
  `initialize` + `initialized` handshake, then one read-only
  `account/rateLimits/read` with `excludeResetCreditDetails: true` and
  `supportsLunaReserve: false`. `rateLimitsByLimitId` is used when present; the
  legacy `rateLimits` view is only a fallback, so buckets are not duplicated.
  Only that child process is terminated. Credit balances are informational and
  never treated as spending authorization. `AI_QUOTA_CODEX_BIN` may override the
  resolved `codex.exe` path.
- **Antigravity** — `agy usage --json`; `command.data.groups[].buckets[]`
  `remaining_fraction` is normalized to a percentage. Groups and windows are
  preserved individually. The command performs no inference (zero tokens).

## Cache

- Location on Windows is `%LOCALAPPDATA%\Strategist\quota\<provider>.json`
- TTL: 300 seconds; `--refresh` bypasses reads but still writes.
- Only normalized data is stored — no tokens, headers, account IDs or raw
  provider responses.
- Writes are atomic (temp file + `os.replace`), so readers never see partial JSON.
- If a live query fails, an existing cache is served as `state: "stale"` with the
  error attached, and its quotas are reported as `unknown`.

## Limitations

- Quota data describes subscription allowance only. It does not establish model
  availability, hardware capacity, or permission to spend paid credits.
- Ollama has no subscription quota; this utility does not probe it.
- A provider that is out of quota may still have reset credits available; those
  are never redeemed automatically.
- Windows only (Credential Manager, process signalling).

