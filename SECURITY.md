# Security

Report a vulnerability privately on this repository's **Security** tab, under **Report a
vulnerability**.

## How sessions are confined

A pull request's text and code can steer the agent that reviews it. So each agent session runs in
its own [Capsem VM](docs/capsem.md), deleted when it ends, and:

- never holds the GitHub token or the main model's key;
- reaches only the model providers and a list of hosts, through proxies that refuse this machine and
  private addresses;
- with private data, reaches only the model providers.

Only trusted authors' pull requests are reviewed automatically.

## What is not protected

- The model provider sees everything an agent reads, private code included.
- An allowed host, GitHub included, can receive what a session read. Keep
  [`egress.allow`](docs/configuration.md#network) short.
- A Codex check holds its own login. Use one made for oakagent.
- An escape from the VM reaches what oakagent's user can read, the GitHub token included.
- A steered agent can post misleading comments.

## Where to run it

On a machine with nothing else of value, as a user of its own with no root or Docker access.
