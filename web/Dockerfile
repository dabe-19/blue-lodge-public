# ── Multi-Stage Layered Dockerfile: George Web Sidecar ──────────
# Stage 1: Dependency Cache & Compilation
FROM rust:slim-bookworm AS builder

WORKDIR /usr/src/george-web

# Install build dependencies
RUN apt-get update && apt-get install -y pkg-config libssl-dev && rm -rf /var/lib/apt/lists/*

# Layer 1: Cache Cargo dependencies separately from source code
COPY Cargo.toml Cargo.lock ./
RUN mkdir src && echo "fn main() {}" > src/main.rs && \
    cargo build --release && \
    rm -rf src

# Layer 2: Copy actual source and compile production binary
COPY src ./src
RUN touch src/main.rs && cargo build --release

# ── Stage 2: Lightweight Minimal Runtime ─────────────────────────
FROM debian:bookworm-slim AS runtime

WORKDIR /app

# Install runtime dependencies for George Web, embedded PTY ./lodge agent loop, and Kubernetes self-management
RUN apt-get update && apt-get install -y \
    bubblewrap \
    ca-certificates \
    curl \
    ffmpeg \
    git \
    iproute2 \
    jq \
    mosquitto-clients \
    openssh-client \
    poppler-utils \
    procps \
    python3 \
    python3-pip \
    python3-venv \
    ripgrep \
    sqlite3 \
    tini \
    zstd \
    && curl -fsSL "https://dl.k8s.io/release/$(curl -L -s https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl" -o /usr/local/bin/kubectl \
    && chmod +x /usr/local/bin/kubectl \
    && curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh \
    && git config --system --add safe.directory '*' \
    && rm -rf /var/lib/apt/lists/*

# Pre-bake a container-local venv (/opt/lodge-venv) so mounted /workspace nodes
# always have core pure-Python + optional extras on PATH out of the box.
ARG INSTALL_HEAVY_EXTRAS=1
RUN uv venv /opt/lodge-venv \
    && uv pip install --python /opt/lodge-venv/bin/python --no-cache \
        beautifulsoup4 click defusedxml fastjsonschema filelock \
        google-auth google-auth-oauthlib html2text httpx jsonschema \
        markdown-it-py pydantic pygments pyyaml requests rich tqdm typer websocket-client \
    && if [ "$INSTALL_HEAVY_EXTRAS" = "1" ]; then \
        uv pip install --python /opt/lodge-venv/bin/python --no-cache \
            "cbor2<6.0.0" cryptography gguf lxml lxml-html-clean numpy pillow \
            py-clob-client pycardano pymupdf pypdf trafilatura; \
       fi

# Copy compiled binary from builder
COPY --from=builder /usr/src/george-web/target/release/george-web /usr/local/bin/george-web

# Copy default static assets
COPY static ./static

# Expose web server port
EXPOSE 3000

ENV LODGE_DIR=/workspace \
    PORT=3000 \
    PATH="/opt/lodge-venv/bin:${PATH}"

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/george-web"]
