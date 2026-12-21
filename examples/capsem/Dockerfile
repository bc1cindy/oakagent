# A starting point for the image of oak's Capsem sessions. See docs/capsem.md.
#
# The command runs as uid and gid 1000, so the image needs them. The guest end needs only
# python3 and GNU tar; oak sends it with each session. Add the tools the reviewed repositories
# build with.
# Tools that sandbox.capsem_provided names must sit at the same paths as on the host, readable
# by uid 1000 and writable only by root, except that a path under /home/<name> goes under
# /srv/home/<name>: the guest end links /home/<name> there, off Capsem's slow shared /home. With
# the service user's home at /home/oakagent, whose folder in the VM uid 1000 owns:
#
#   COPY --chown=0:0 rustup/ /srv/home/oakagent/.rustup/
#   RUN chown 1000:1000 /srv/home/oakagent
#
#   docker build -t registry.example:5000/oak/agent:2026-12-16 .
#   docker push registry.example:5000/oak/agent:2026-12-16
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential pkg-config git curl ca-certificates python3 python3-venv nodejs \
 && rm -rf /var/lib/apt/lists/* \
 && id -u 1000 >/dev/null && getent group 1000 >/dev/null
CMD ["sleep", "infinity"]
