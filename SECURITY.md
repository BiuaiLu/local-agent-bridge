# Security

Local Agent Bridge runs tasks — including code execution by local agents — on
the machine it runs on. Treat access to it as access to that machine.

- Keep `host` on `127.0.0.1` or a private tunnel interface (e.g. Tailscale).
  Never expose the bridge to the public internet or port-forward it.
- The Bearer token in `config.json` is the only authentication. Keep it
  secret, never commit `config.json`, and rotate it by clearing the `token`
  field and restarting if it may have leaked.
- `workdir_whitelist` limits where agents may work. Keep it as narrow as
  your workflow allows.
- `skip_permissions` options are off by default. Turning them on lets an
  agent act without approval prompts.

To report a vulnerability, open a GitHub issue without exploit details, or
contact the maintainer through their GitHub profile.
