FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS builder
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates git make gcc libc6-dev gcc-arm-none-eabi binutils-arm-none-eabi \
    libnewlib-arm-none-eabi gcc-aarch64-linux-gnu libc6-dev-arm64-cross dpkg-dev \
    python3 python3-pytest python3-serial python3-greenlet python3-cffi python3-jinja2 \
    python3-can python3-numpy python3-yaml
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ffmpeg python3-pil
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssl mosquitto python3-venv && python3 -m venv --system-site-packages /venv && /venv/bin/python -m pip install paho-mqtt==2.1.0 PyJWT==2.15.1 qrcode==7.4.2
RUN apt-get update && apt-get install --no-install-recommends -y zbar-tools
RUN /venv/bin/python -m pip install --only-binary=:all: websockets==16.0
COPY LICENSE NOTICE ./
COPY unofficial/ ./unofficial/
RUN --network=none /venv/bin/python -m pytest -q unofficial/tests
RUN python3 -m unofficial.plus4_firmware build --out /release && \
    python3 -m unofficial.plus4_firmware verify --out /release && \
    cd /release && sha256sum --check SHA256SUMS
RUN --network=none dpkg-deb -x /release/*.deb /stack && \
    cd /stack/usr/share/plus4-unofficial/recipe && python3 -m unofficial.simulate ..

FROM scratch AS package
COPY --from=builder /release/ /
