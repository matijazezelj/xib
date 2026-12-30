# One small Ubuntu server with its own kernel. /seed holds its cloud-init files, made by fleet.py.
set -e
[ -f /disk/disk.qcow2 ] || qemu-img create -q -f qcow2 -F qcow2 -b /base.img /disk/disk.qcow2 14G
xorriso -as genisoimage -quiet -output /tmp/seed.iso -volid cidata -joliet -rock /seed/user-data /seed/meta-data 2>/dev/null
forward=""
for port in 22 $PORTS; do forward="$forward,hostfwd=tcp::$port-:$port"; done
exec qemu-system-x86_64 -enable-kvm -cpu host -smp 2 -m "${MEMORY:-2048}" -nographic -serial mon:stdio -display none \
  -drive file=/disk/disk.qcow2,if=virtio -drive file=/tmp/seed.iso,if=virtio,format=raw,readonly=on \
  -netdev "user,id=n0$forward" -device virtio-net-pci,netdev=n0
