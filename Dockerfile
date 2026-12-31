FROM python:3.14-slim AS python-base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    POETRY_HOME="/opt/poetry" \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    POETRY_NO_INTERACTION=1 \
    PYSETUP_PATH="/opt/venv" \
    VENV_PATH="/opt/venv/.venv"
ENV PATH="$POETRY_HOME/bin:$VENV_PATH/bin:$PATH"

FROM python-base AS builder-base
RUN apt-get update \
  && apt-get install -y --no-install-recommends curl build-essential libffi-dev libssl-dev libxml2-dev libxslt1-dev zlib1g-dev libxslt-dev libjpeg-dev libwebp-dev \
  && rm -rf /var/lib/apt/lists/*
# rustc is needed to compile Python packages
RUN curl https://sh.rustup.rs -sSf | bash -s -- -y
ENV PATH="/root/.cargo/bin:${PATH}"
RUN curl -sSL https://install.python-poetry.org | python3 -
WORKDIR $PYSETUP_PATH
COPY poetry.lock pyproject.toml ./
RUN poetry install --only main --compile
# Fail the build if SQLAlchemy fell back to pure Python (no matching wheel)
RUN python -c "from sqlalchemy.util import has_compiled_ext; assert has_compiled_ext()"

FROM python-base AS production
# ffmpeg: optional at runtime (app.ffmpeg.is_available() fails open), but
# bundled here so video/audio uploads get duration/poster/compatibility
# checking out of the box. Adds ~250 MiB even with --no-install-recommends.
# No -dev packages here: the lxml and Pillow wheels bundle their own native
# libraries, and the headers (plus libc6-dev) only add CVEs to the image.
RUN apt-get update \
  && apt-get install -y --no-install-recommends ffmpeg \
  && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 1000 microblogpub \
  && useradd --uid 1000 --gid microblogpub --shell /bin/bash microblogpub
COPY --from=builder-base $PYSETUP_PATH $PYSETUP_PATH
# Nothing installs packages at runtime, so drop pip from the venv and the base
# image: its vendored libraries only add CVEs.
RUN python -m pip uninstall -y pip \
  && /usr/local/bin/python -m pip uninstall -y --root-user-action=ignore pip
COPY --chown=1000:1000 . /app/
# Ship bytecode: PYTHONDONTWRITEBYTECODE means nothing is ever cached at
# runtime, so without this every process recompiles each module on start.
RUN python -m compileall -q /app/app /app/activitypub /app/tasks.py
# Keep a pristine copy of the bundled static assets. app/static is mounted as a
# Docker volume at runtime (so generated CSS/favicon/emoji persist), and the
# entrypoint repopulates that volume from this snapshot whenever it is empty —
# e.g. after the volume has been removed. See misc/docker_start.sh.
RUN cp -a /app/app/static /app/app/static.dist
USER microblogpub
WORKDIR /app
EXPOSE 8000
CMD ["./misc/docker_start.sh"]
