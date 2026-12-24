# Getting started

You need Linux 6.12 or later, or Windows with WSL2, with KVM; Python 3.12.11, 3.13.4 or later; git;
[OpenCode](https://opencode.ai); and a GitHub account for the bot.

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

Pull request code runs in a virtual machine. This installs it on Debian or Ubuntu, asks for root
once, and runs a test:

```sh
oakagent vm install
```

[capsem.md](capsem.md) says what it does.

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

- **Your project's rules.** The reviewer reads the repository's `AGENTS.md`. It can also read a
  specification or your team's notes: [context](configuration.md#context-for-the-reviewer).
- **Hints on where to look**, from [Open Code Review](https://github.com/alibaba/open-code-review):
  `npm install -g @alibaba-group/open-code-review`. The samples read them once its `ocr` command is
  on the `PATH` of the service; `review.ocr` set to `false` turns them off.
- **A second opinion.** Codex: `CODEX_HOME=<home>/codex codex login`, as the user oakagent runs as.
  Claude: give the token from `claude setup-token` to `oakagent secret set claude-token`, then run
  `oakagent config set models.crosscheck_fallback_model opus`.
- **More checks**, such as typos or an ACK on clean pull requests:
  [optional stages](configuration.md#optional-stages).
- **The dashboard**: [desktop/README.md](../desktop/README.md).
