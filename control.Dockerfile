# TierHopper's cloud service (scheduler + HTTPS endpoints). Deployed with `tierhopper control deploy`.
# Versions come from uv.lock: the service runs exactly what the tests ran.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy TIERHOPPER_PLACE=cloud
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# the package ships this example (pyproject force-include)
COPY examples/hello-gpu ./examples/hello-gpu
RUN uv sync --frozen --no-dev --extra full --extra control
CMD ["/app/.venv/bin/python", "-m", "tierhopper.control_plane.server"]
