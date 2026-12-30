FROM python:3.14-slim

# The build context is this folder, plus core's modules as a second, named
# one. Never the repository root: it holds .env files and local data, and has
# no .dockerignore. Needs BuildKit:
#   docker build --build-context classes=core/classes -f dashboard/Dockerfile dashboard

WORKDIR /app

# Dependencies first: this layer is cached unless requirements.txt changes.
COPY requirements.txt .
RUN pip --no-cache-dir install -r requirements.txt

COPY . /app/dashboard
# Every module, not a list that could go stale. dashboard_boundary_tests.py
# checks that nothing the dashboard reaches needs the bot's runtime, which is
# not installed here. *.py keeps a local __pycache__ out.
COPY --from=classes *.py /app/classes/

# The release tag (release.yaml passes it), shown in the page footer. After
# the COPYs so the dependency layer stays cached across releases.
ARG APP_VERSION=""
ENV APP_VERSION=$APP_VERSION \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# A number, so Kubernetes can tell it is not root. The chart uses the same.
USER 10001:10001

# --no-proxy-headers: uvicorn would otherwise rewrite the client's address
# from X-Forwarded-For for a local peer, past DASHBOARD_TRUSTED_PROXIES.
CMD ["python", "-m", "uvicorn", "dashboard.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
