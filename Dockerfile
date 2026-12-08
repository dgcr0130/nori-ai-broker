FROM python:3.12.10-slim-bookworm AS build
WORKDIR /build
COPY pyproject.toml requirements.lock ./
COPY src ./src
RUN pip install --no-cache-dir -c requirements.lock setuptools \
    && pip install --no-cache-dir --no-build-isolation -c requirements.lock --prefix=/install .

FROM python:3.12.10-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/nori-ai-broker
COPY --from=build /install/ /usr/local/
COPY alembic.ini ./
COPY migrations ./migrations
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "nori_ai_broker.api"]
