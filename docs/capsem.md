# Sessions in a Capsem VM

Each session runs in a [Capsem](https://github.com/google/capsem) VM of its own, created from a
container image and deleted when the session ends. Capsem needs KVM. oakagent runs no session until
`sandbox.capsem_image` names the image.

## Set it up

The steps need root once. The files are in [examples/capsem](../examples/capsem).

1. Install Capsem and add the service user to the `kvm` group.
2. Run the box router on `127.0.0.1:80` with
   [boxrouter.service](../examples/capsem/boxrouter.service). It runs
   `src/oakagent/basis/sandbox/boxrouter.py`. Set `--allow` to the service user's uid.
3. Run a Capsem service for the service user with
   [capsem-oakagent.service](../examples/capsem/capsem-oakagent.service),
   [settings.toml](../examples/capsem/settings.toml) and
   [rules.toml](../examples/capsem/rules.toml), which refuse every host but the router.
4. Name the image in `config.json`:

   ```json
   "sandbox": {
     "capsem_image": "ghcr.io/bc1cindy/oakagent/agent:2026-12-24",
     "capsem_home": "/var/lib/oakagent/capsem"
   }
   ```

   It is public, for x86-64, and has Rust, Go, Node.js, Python and a C and C++ compiler.

[configuration.md](configuration.md#agents-and-the-sandbox) lists the other `sandbox` keys.

## An image of your own

Build one when the reviewed repositories need other tools: start `FROM` the published image, or
from its [Dockerfile](../examples/capsem/Dockerfile). It needs uid and gid 1000, Python 3 and GNU
tar.

1. Push it to a registry, and put that registry in the `[images]` section of `settings.toml`.
2. Run [publish-rootfs.sh](../examples/capsem/publish-rootfs.sh) for each new image. It publishes
   the image's root as EROFS and the catalog that `settings.toml` names. Without it, each VM
   unpacks the whole image, which Capsem 0.7.2 allows 90 seconds.
3. Name it in `sandbox.capsem_image`. In `sandbox.capsem_provided`, list the host's tool folders
   that the image holds at the same place, such as `~/.rustup`.

[try-image.sh](../examples/capsem/try-image.sh) reads every file and runs a test with each toolchain
of the published image.

## The base VM

The first session of an image creates its VM from the image. Before that session starts, oakagent
copies the VM as `oakbase-<hash>`, which stays stopped and takes no memory. Later sessions start a
copy of it, which is much faster than setting up the image again. The base is made again once a
day, so a new image pushed under the same tag can take a day to be used; a new tag is used at once.

oakagent asks each VM it creates from the image for a public address, by HTTP and HTTPS, before that
VM is used or copied. The copies are not asked again. If anything but
Capsem's refusal answers, the run stops: the service lacks the rules of
[rules.toml](../examples/capsem/rules.toml).

## Crates

`cargo fetch` runs in a VM too, and sees only the manifests and lockfiles. Each different set of
them has a cache of its own, so what one pull request's fetch leaves is read only by reviews of the
same set. The first review of a new set downloads its crates again. The
caches of one visibility start over past 8 GB.

## Optional tools

oakagent uses two tools when they are on the host's `PATH`, and works without them:

- `ocr`, from [Open Code Review](https://github.com/alibaba/open-code-review), gives each review
  hints on where to look. It needs Node.js in the image.
- [`typos`](https://github.com/crate-ci/typos) runs a repository's own spelling check, for the typos
  comment. Install the release binary: one built by Nix needs libraries the image lacks.

oakagent copies them into the VM. When one fails, the review goes on without it.

## Limits

- A session never reaches the host's Nix daemon.
- Restarting the box router drops every registered session's routes.
