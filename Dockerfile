FROM python:3.15-slim-trixie AS stage
WORKDIR /src
COPY bin/calendar-runtime.txt .
RUN --mount=type=bind,target=/checkout python3 - <<'PYTHON'
from pathlib import Path
import shutil
for entry in Path("calendar-runtime.txt").read_text().splitlines():
    target = Path("/runtime") / entry
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path("/checkout") / entry, target)
PYTHON

FROM python:3.15-slim-trixie

ARG BUILD_DATE
ARG VCS_REF
ARG VERSION
ARG USERNAME=inkplate
ARG HOMEDIR=/srv/inkplate

LABEL org.opencontainers.image.title="Inkplate 10 Weather Calendar" \
    org.opencontainers.image.description="Server renderer for the Inkplate 10 weather calendar" \
    org.opencontainers.image.url="https://github.com/OrangeSpyderMan/inkplate10-weather-cal" \
    org.opencontainers.image.source="https://github.com/OrangeSpyderMan/inkplate10-weather-cal" \
    org.opencontainers.image.licenses="MIT" \
    org.opencontainers.image.variant="pillow" \
    org.opencontainers.image.created="${BUILD_DATE}" \
    org.opencontainers.image.revision="${VCS_REF}" \
    org.opencontainers.image.version="${VERSION}"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    INKPLATE_LOG_CONFIG=/srv/inkplate/server/logging.service.ini

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates isc-dhcp-client; \
    rm -rf /var/lib/apt/lists/*

# Keep the application tree independent of the distribution home-directory mode.
RUN useradd --no-create-home --user-group --home-dir "${HOMEDIR}" "${USERNAME}"

WORKDIR ${HOMEDIR}

COPY server/requirements-common.txt server/requirements-pillow.txt /tmp/requirements/
RUN pip install --upgrade pip setuptools wheel \
    && pip install \
        -r /tmp/requirements/requirements-common.txt \
        -r /tmp/requirements/requirements-pillow.txt \
    && rm -rf /tmp/requirements

COPY --from=stage /runtime/ ${HOMEDIR}/
RUN mkdir -p ${HOMEDIR}/server/config ${HOMEDIR}/server/data ${HOMEDIR}/server/diagnostics \
    && chmod 0755 ${HOMEDIR}/server/container_entrypoint.py \
    && chown ${USERNAME}:${USERNAME} ${HOMEDIR}/server/data ${HOMEDIR}/server/diagnostics \
    && chmod 0755 "${HOMEDIR}"

EXPOSE 8080
CMD ["/srv/inkplate/server/container_entrypoint.py"]
USER ${USERNAME}
RUN test -r .version.json && test -x server/container_entrypoint.py \
    && test ! -w . && test ! -w server && test ! -w .version.json \
    && test -w server/data && test -w server/diagnostics
