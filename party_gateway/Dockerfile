# Party Gateway – shairport-sync (classic AirPlay, MQTT, bez zvuku) + orchestrátor v Pythonu
ARG BUILD_FROM=alpine:3.22

FROM alpine:3.22 AS builder
ARG SPS_VERSION=5.8.2
RUN apk add --no-cache build-base autoconf automake libtool git pkgconf \
      popt-dev libconfig-dev openssl-dev avahi-dev mosquitto-dev ffmpeg-dev soxr-dev
RUN git clone --depth 1 --branch "${SPS_VERSION}" https://github.com/mikebrady/shairport-sync.git /src
WORKDIR /src
RUN autoreconf -fi \
 && ./configure --sysconfdir=/etc --with-ssl=openssl --with-avahi --with-dummy \
      --with-metadata --with-mqtt-client --with-soxr \
 && make -j"$(nproc)" \
 && make DESTDIR=/out install

FROM alpine:3.22
RUN apk add --no-cache popt libconfig openssl avahi avahi-tools dbus mosquitto-libs soxr \
      ffmpeg-libavcodec ffmpeg-libavformat ffmpeg-libavutil ffmpeg-libswresample \
      python3 py3-aiohttp py3-paho-mqtt tzdata \
 && rm -f /etc/avahi/services/*
COPY --from=builder /out/usr/local/bin/shairport-sync /usr/local/bin/shairport-sync
COPY rootfs/ /
RUN chmod +x /run.sh
CMD ["/run.sh"]
