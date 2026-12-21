#!/bin/bash
# Test install in a VM: fresh RAM disk, unattended, powers off when done.
# Copy to deb as ~/lbtest/run-install.sh with test.iso, vmlinuz, initrd beside it.
cd ~/lbtest
rm -f /dev/shm/lbtest.qcow2 install.log
qemu-img create -q -f qcow2 /dev/shm/lbtest.qcow2 25G
sudo qemu-system-x86_64 -enable-kvm -cpu host -m 4096 -smp 4 -name lbtest \
  -pidfile ~/lbtest/qemu.pid \
  -drive file=/dev/shm/lbtest.qcow2,if=virtio,format=qcow2 \
  -cdrom test.iso -kernel vmlinuz -initrd initrd \
  -append "autoinstall console=ttyS0,115200n8 ---" \
  -nic user,model=virtio-net-pci -display none -chardev socket,id=s0,path=/home/fred/lbtest/serial.sock,server=on,wait=off,logfile=/home/fred/lbtest/install.log -serial chardev:s0 -no-reboot
echo "qemu exited: $?"
