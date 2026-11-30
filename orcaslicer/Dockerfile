# The same base is also named in build.yaml; override either to pin a specific version of the OrcaSlicer image.
ARG BUILD_FROM=lscr.io/linuxserver/orcaslicer:latest
FROM ${BUILD_FROM}

# Turns the add-on's options into the image's login settings, prepares the shared folder, then starts the image as usual.
COPY ha-entry.sh /ha-entry.sh
RUN chmod 0755 /ha-entry.sh

ENTRYPOINT ["/ha-entry.sh"]
