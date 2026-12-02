# Third-party components

VisualNMS is fetched separately at the revision pinned in the launcher. Its bundled browser terminal and runtime dependencies retain their upstream notices. [VisualNMS notices](https://github.com/weblab-network/visualnms/blob/main/THIRD_PARTY.md)

The campus runs separate Weblab FRRouting, LL2S and Alpine images. Their packages and notices travel with those images. The Weblab FRRouting project documents its build, patches and corresponding sources. LL2S documents its switching implementation and separate Open vSwitch dependency. [Weblab FRRouting](https://github.com/weblab-network/weblab/tree/main/packaging/frr) · [LL2S](https://github.com/weblab-network/ll2s) · [Alpine Linux](https://www.alpinelinux.org/)

The demo builds its SSH and Telnet device images locally from Alpine packages. OpenSSH provides the SSH server, BusyBox provides the Telnet daemon and login program, and OpenDoas runs the observer’s permitted device queries and starts the native LL2S CLI for maintenance. [OpenSSH](https://www.openssh.com/portable.html) · [BusyBox](https://busybox.net/) · [OpenDoas](https://github.com/Duncaen/OpenDoas)
