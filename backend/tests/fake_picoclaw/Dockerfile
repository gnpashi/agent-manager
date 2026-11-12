# Build context must contain the prebuilt static binary `picoclaw`
# (see tests/fake_picoclaw/build.sh). FROM scratch so no registry pull is needed.
FROM scratch
ENV HOME=/root
COPY picoclaw /usr/local/bin/picoclaw
COPY picoclaw /usr/local/bin/wget
COPY picoclaw /usr/local/bin/rm
ENV PATH=/usr/local/bin
ENTRYPOINT ["/usr/local/bin/picoclaw", "entrypoint"]
