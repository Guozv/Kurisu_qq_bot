ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
ARG OFFLINE=0
COPY deploy/sandbox/requirements.txt /tmp/
COPY deploy/sandbox/wheels/ /tmp/wheels/
RUN if [ "$OFFLINE" = "1" ]; then export PIP_NO_INDEX=1; fi && \
    python -m pip install --only-binary=:all: --no-cache-dir --find-links=/tmp/wheels -r /tmp/requirements.txt && \
    rm -rf /tmp/wheels /tmp/requirements.txt
RUN install -d -m 0755 /usr/local/share/fonts
COPY --chmod=0644 services/steam_notifier/assets/NotoSansCJKsc-Regular.otf /usr/local/share/fonts/NotoSansCJKsc-Regular.otf
COPY --chmod=0644 deploy/sandbox/entry.py /entry.py
ENV MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib HOME=/tmp OPENBLAS_NUM_THREADS=2 OMP_NUM_THREADS=2
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/python", "-IB", "/entry.py"]
