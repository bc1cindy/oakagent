# Getting started

You need Linux, or Windows with WSL2, with KVM and [Capsem](capsem.md); Python 3.12.11, 3.13.4 or
later; git; [OpenCode](https://opencode.ai); and a GitHub account for the bot.

## 1. Install

```sh
uv tool install --python '>=3.13.4,<3.14' git+https://github.com/bc1cindy/oakagent
oakagent init
```

`init` asks for the owner to review, the bot's login and token, the provider, the models and a daily
token cap. It prints a link that makes the token with the
[right permissions](configuration.md#the-github-token). It starts in dry mode, which posts nothing.

## 2. Add the model key

```sh
oakagent secret set model-key < key.txt
```

`oakagent models` lists the provider's models. Use different ones for `models.review` and
`models.verify` where you can. With OpenRouter, `oakagent connect openrouter --limit 20` gets a key
capped at 20 dollars through the browser instead; add `--replace` to leave another provider.

## 3. Choose what to review

```sh
oakagent config set github.repos '["acme/widget"]'
oakagent config set github.trusted_authors '["alice", "bob"]'
```

By default oakagent reviews pull requests by the owner and by members of the organization.
`oakagent repos` and `oakagent people` list what the token sees and who is trusted.

## 4. Set up the sandbox

Pull request code runs in a virtual machine. [Set up Capsem](capsem.md), then name the image:

```sh
oakagent config set sandbox.capsem_image ghcr.io/bc1cindy/oakagent/agent:2026-12-24
```

## 5. Try it

```sh
oakagent check
oakagent run-one acme/widget 42
```

`check` says how to fix each line that fails. `run-one` prints how many comments it would post and
the run folder; `final.json` there lists them under `post`. Try a few pull requests you know.

## 6. Go live

Read [where to run it](../SECURITY.md#where-to-run-it) first.

```sh
oakagent mode live
oakagent service install
```

The [service](running.md) looks for work about every 15 minutes.

## Optional

- **A second opinion.** Codex: `CODEX_HOME=<home>/codex codex login`, as the user oakagent runs as.
  Claude: give the token from `claude setup-token` to `oakagent secret set claude-token`, then run
  `oakagent config set models.crosscheck_fallback_model opus`.
- **More checks**, such as typos or an ACK on clean pull requests:
  [optional stages](configuration.md#optional-stages).
- **The dashboard**: [desktop/README.md](../desktop/README.md).
