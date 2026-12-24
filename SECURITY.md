# Security

Report a vulnerability privately on this repository's **Security** tab, under **Report a
vulnerability**.

## How sessions are confined

A pull request's text and code can steer the agent that reviews it. So each agent session runs in
its own [Capsem VM](docs/capsem.md), deleted when it ends, and:

- never holds the GitHub token, a model's key or a Codex or Claude login;
- reaches only the model providers and a list of hosts, through proxies that refuse this machine and
  private addresses;
- with private data, reaches only the model providers.

Only trusted authors' pull requests are reviewed automatically.

## Remaining risks

- The model provider sees everything an agent reads, private code included.
- With `chat.web` on, the chat's sessions over public code reach every public host.
- An allowed host, GitHub included, can receive what a session read. Keep
  [`egress.allow`](docs/configuration.md#network) short.
- A steered agent can post a misleading comment, miss a bug or, with `fix.run` live, push a bad
  change to the bot's fork. Review its work before you merge.
- If a flaw in the VM itself let a session out, it could read what oakagent's user can, the GitHub
  token included.

## Where to run it

On a machine with nothing else of value, as a user of its own with no root or Docker access.
