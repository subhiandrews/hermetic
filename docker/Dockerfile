# Two images come from this file. The default target is the CLI (no server libraries);
# `--target dashboard` adds the dashboard extra, so `hermetic serve` and `hermetic db` work.
# Base images are pinned by digest so published images change only through a repo change.
# Refresh the digests deliberately (docker buildx imagetools inspect <image>).
FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928 AS build
COPY --from=ghcr.io/astral-sh/uv:0.5@sha256:7bff3c3776ec467fc1437960f2c469d8beb30f536a6465a3350c647ccd260ec2 /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock build-constraints.txt README.md LICENSE ./
COPY src ./src
# Build the wheel with hash-pinned build requirements, and export the locked runtime
# dependencies (with hashes) so the image installs exactly what CI tested instead of
# re-resolving at release time: once for the CLI, once with the dashboard extra.
RUN uv build --wheel --build-constraints build-constraints.txt --require-hashes --out-dir /dist \
 && uv export --locked --no-dev --no-emit-project --format requirements-txt -o /dist/requirements.txt \
 && uv export --locked --no-dev --no-emit-project --extra dashboard --format requirements-txt \
      -o /dist/requirements-dashboard.txt

# The CLI and the dashboard share everything but the requirements file.
FROM python:3.15-slim@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928 AS base
RUN useradd --create-home --uid 1000 hermetic
USER hermetic
WORKDIR /work
ENTRYPOINT ["hermetic"]
CMD ["--help"]

FROM base AS dashboard
USER root
RUN --mount=type=bind,from=build,source=/dist,target=/dist \
    pip install --no-cache-dir --require-hashes -r /dist/requirements-dashboard.txt \
 && pip install --no-cache-dir --no-deps /dist/*.whl
USER hermetic

# Last, so a plain `docker build` produces the CLI image.
FROM base AS cli
USER root
RUN --mount=type=bind,from=build,source=/dist,target=/dist \
    pip install --no-cache-dir --require-hashes -r /dist/requirements.txt \
 && pip install --no-cache-dir --no-deps /dist/*.whl
USER hermetic
