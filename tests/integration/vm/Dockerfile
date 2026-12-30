FROM alpine:3.22
RUN apk add --no-cache qemu-system-x86_64 qemu-img xorriso
COPY run.sh /run.sh
ENTRYPOINT ["/bin/sh", "/run.sh"]
