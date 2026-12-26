# OPA runs as a sidecar with its policy API bound to 127.0.0.1 (see
# openshift/qontract-api.yaml). Probes use OPA's diagnostic listener
# (--diagnostic-addr) over HTTP, so they don't depend on a shell or curl
# in this image.
FROM registry.access.redhat.com/ubi10/ubi-minimal@sha256:370f1ad9dd0476c032fd13e8d62804ae1d076721300eaa28146ca4c9a9fe0686 AS base
COPY --from=openpolicyagent/opa:1.23.3-static@sha256:897ef5d4b6620fdefbf24cc2bcb82d1fddc66d0f89235f4ca723710b722323a2 /opa /opa

ENV PATH=${PATH}:/ \
    IS_TESTED_FLAG="/tmp/is_tested"

USER 1000:1000

COPY LICENSE /licenses/
COPY opa/authz /authz

#
# Test image
#
FROM base AS test
COPY --from=ghcr.io/open-policy-agent/regal:0.45.0@sha256:9547ecb817630984044c32fa78a84613fbeb0048324c07ea0003086ae0fb17d7 /ko-app/regal /bin/regal

USER 0
RUN microdnf install -y make
USER 1000:1000

COPY opa/Makefile /
RUN make -C / test
RUN touch ${IS_TESTED_FLAG}

#
# Prod image
#
FROM base AS prod
COPY --from=test ${IS_TESTED_FLAG} ${IS_TESTED_FLAG}

ENTRYPOINT ["/opa"]
CMD ["run"]
