FROM nvidia/cuda:13.0.2-devel-ubuntu24.04

COPY --from=ghcr.io/astral-sh/uv:0.12.1 /uv /bin/uv

ENV DEBIAN_FRONTEND=noninteractive \
    VIRTUAL_ENV=/opt/freetoken \
    PATH="/opt/freetoken/bin:${PATH}" \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-venv ca-certificates git build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && uv venv --python /usr/bin/python3 /opt/freetoken \
    && uv pip install --python /opt/freetoken/bin/python "freetoken[accel]==0.2.3" \
    && ft --version

EXPOSE 1919
ENTRYPOINT ["ft"]
