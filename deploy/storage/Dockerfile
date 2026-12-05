# Garage with its configuration inside: the deploy builds it on the Docker server, where a
# file of this repository could not be mounted. --single-node lays out the one node, and
# --default-bucket creates the bucket and the service's key from GARAGE_DEFAULT_* (Garage 2.3
# and later); a restart finds them and changes nothing.
FROM dxflrs/garage:v2.6.0
COPY garage.toml /etc/garage.toml
HEALTHCHECK --interval=15s --timeout=10s --start-period=20s --retries=5 \
    CMD ["/garage", "status"]
CMD ["/garage", "server", "--single-node", "--default-bucket"]
