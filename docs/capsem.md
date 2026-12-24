# Sessions in a Capsem VM

Each session runs in a [Capsem](https://github.com/google/capsem) VM of its own, created from a
container image and deleted when the session ends. Capsem needs KVM. oakagent runs no session until
`sandbox.capsem_image` names the image.

## Set it up

On x86-64 Debian or Ubuntu with systemd, KVM and Linux 6.12 or later, as the user oakagent runs as:

```sh
oakagent vm install
```

Debian 13 and Ubuntu 26.04 have such a kernel. Ubuntu 24.04 needs the package
`linux-generic-hwe-24.04` and a restart.

It:

1. downloads Capsem and its kernel, checks them against the digests oakagent pins, and unpacks them
   in the home's `capsem` folder;
2. runs one script as root, which installs two systemd units: the box router, on `127.0.0.1:80`, and
   a Capsem service that runs as this user and refuses its VMs every host but the router;
3. starts a test VM, checks that it reaches no public address, and passes a file through it;
4. sets `sandbox.capsem_home` and `sandbox.capsem_image` in `config.json`. The image,
   `ghcr.io/bc1cindy/oakagent/agent:2026-12-24`, is public and has Rust, Go, Node.js, Python and a C
   and C++ compiler.

`--print-root` prints the script and changes nothing. When the user cannot become root, step 2 stops
the command: run the printed script as root, then run `oakagent vm install` again.

Run it again after you update oakagent or change `review.agent_concurrency` or
`sandbox.vm_memory_mb`. It asks for root only when a unit changes, and restarting one ends the
sessions that are running.

A machine has one box router and one such Capsem service. To let the Capsem of another user share the
router, add `--allow UID --capsem FOLDER` to the `ExecStart` of `boxrouter.service`, with the folder
of its programs.

To remove it, run `systemctl disable --now boxrouter capsem-oakagent` as root, and delete the two
units in `/etc/systemd/system`, `/usr/local/lib/boxrouter` and the `capsem` folder.

[configuration.md](configuration.md#agents-and-the-sandbox) lists the other `sandbox` keys.

## An image of your own

Build one when the reviewed repositories need other tools: start `FROM` the published image, or
from its [Dockerfile](../examples/capsem/Dockerfile). It needs uid and gid 1000, Python 3 and GNU
tar.

1. Push it to a registry, and put that registry in the `[images]` section of `settings.toml`, in the
   `capsem` folder. Then restart `capsem-oakagent`.
2. Run [publish-rootfs.sh](../examples/capsem/publish-rootfs.sh) for each new image. It publishes
   the image's root as EROFS and the catalog that `settings.toml` names. Without it, each VM
   unpacks the whole image, which Capsem 0.7.2 allows 90 seconds.
3. Run `oakagent vm install --image IMAGE`, which tries it and names it in the config. In `sandbox.capsem_provided`, list the host's tool folders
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
Capsem's refusal answers, the run stops: the service lacks the rules in the `capsem` folder's
`rules.toml`.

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
