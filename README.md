<div align="center">

<img src="https://github.com/bc1cindy/oakagent/blob/main/desktop/app/assets/icon/oakdash.png?raw=true" alt="oak agent logo" width="96">

# oak agent

</div>

A GitHub code assistant that checks each finding before it comments.

Agents review each pull request in a sandbox. A curator drops findings that do not hold up, and a
verifier confirms the rest against the code. Only confirmed findings are posted. It starts in dry
mode and posts nothing until you switch it to live.

![Findings over 30 days, step by step: 1154 enter, most are dropped, and 267 are posted. Of 105 comments on merged pull requests, 50 are fixed in the merged code](https://github.com/bc1cindy/oakagent/blob/main/docs/images/findings.png?raw=true)

An example from the
[desktop dashboard](https://github.com/bc1cindy/oakagent/blob/main/desktop/README.md): 30 days of
reviews by [@oakagent](https://github.com/oakagent), the bot this project runs. Yours posts from the
GitHub account you give it.

It runs on Linux 6.12 or later, or on Windows in WSL2, and needs Python 3.12.11, 3.13.4 or later,
git, KVM and [OpenCode](https://opencode.ai). Each session runs in a
[virtual machine](https://github.com/bc1cindy/oakagent/blob/main/docs/capsem.md), which one command
sets up on x86-64 Debian and Ubuntu. The first line below gets a Python that fits when the machine
has none. The dashboard also runs on macOS.

OpenCode runs the reviews with the model you choose, such as Claude or GPT. Claude Code and Codex
are optional, for a second opinion.

```sh
uv tool install --python '>=3.13.4,<3.14' git+https://github.com/bc1cindy/oakagent
oakagent init                          # asks for the owner, the bot's token and the model
oakagent secret set model-key < key.txt
oakagent vm install                    # sets up the sandbox; asks for root once
oakagent check
oakagent run-one acme/widget 42        # dry: posts nothing, prints the run folder
oakagent mode live
oakagent service install               # a review pass about every 15 minutes
```

It reads your repository's `AGENTS.md`, and
[other context](https://github.com/bc1cindy/oakagent/blob/main/docs/configuration.md#context-for-the-reviewer)
you give it.

It can also check typos, Rust doc comments and commit messages, answer trusted people in its
threads, and make the changes they ask for; each is off until you turn it on.

- [Getting started](https://github.com/bc1cindy/oakagent/blob/main/docs/getting-started.md)
- [How a review works](https://github.com/bc1cindy/oakagent/blob/main/docs/how-it-works.md)
- [Configuration](https://github.com/bc1cindy/oakagent/blob/main/docs/configuration.md)
- [Running as a service](https://github.com/bc1cindy/oakagent/blob/main/docs/running.md)
- [Security](https://github.com/bc1cindy/oakagent/blob/main/SECURITY.md)

MIT licensed.
