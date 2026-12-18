FROM docker.io/library/python:3.13-alpine

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY --from=askomics/virtuoso:7.2.9 /usr/local/virtuoso-opensource/lib /usr/local/virtuoso-opensource/lib

RUN apk add --no-cache gcc g++ musl-dev python3-dev unixodbc-dev postgresql-dev libstdc++

WORKDIR /src

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY . /src/
RUN uv sync --locked --no-dev --no-install-project
RUN uv run --no-sync python -c "import pyarrow, polars, oracledb, psycopg2, pyodbc" \
    && uv run --no-sync python -c "import ctypes; ctypes.CDLL('/usr/local/virtuoso-opensource/lib/virtodbc_r.so')"
COPY config.ini.default /src/config.ini

EXPOSE 8000

COPY --chmod=755 entrypoint.sh /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
