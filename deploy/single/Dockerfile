# The rita image for deploy/single (compose) and deploy/k3s. The build context holds one file: a
# prebuilt `rita` binary (install.sh and deploy/k3s/load-image.sh put it there). Nothing is
# downloaded during the build beyond the base image, so it works with no network in the builder.
FROM ubuntu:24.04
COPY rita /usr/local/bin/rita
# State lives on a volume mounted here; the root filesystem is read-only at run time. The directory
# exists in the image, owned by the run-time user, so that a fresh named volume inherits that owner.
RUN install -d -o 65532 -g 65532 -m 0700 /var/lib/rita
ENV RITA_HOME=/var/lib/rita
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/rita"]
# Loopback only. rita refuses any other bind; do not "fix" a container by changing this.
CMD ["console", "--bind", "127.0.0.1:7482"]
