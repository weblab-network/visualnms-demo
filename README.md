# VisualNMS campus demo

Discover a working campus from a single SNMP seed. The default ISP preset extends the original campus with an unnumbered HDLC spoke, iBGP route reflection, and a border router peering over eBGP with an isolated Internet node. Eight FRR routers, four LL2S switches and five Alpine PCs run the network. The original R1–R2–R3 triangle exchanges IS-IS over serial Frame Relay. The monitor discovers the campus over LLDP and graphs its live interface counters.

![VisualNMS campus topology and link traffic](docs/campus.png)

## Start the campus

On a native x86-64 Linux host with rootful Docker Engine, install the [host prerequisites](docs/demo.md#start-the-demo), then run these commands.

```sh
git clone https://github.com/weblab-network/visualnms-demo.git
cd visualnms-demo
sudo make demo
```

Open [the campus on localhost:18769](http://127.0.0.1:18769/) when discovery starts. Select R1 to see its two DLCIs and LMI status. Run `sudo make demo-login` on the host for the observer login, then select **SSH** or **Telnet** on a router or switch. Use `sudo make demo DEMO_TOPOLOGY=classic` for the original ten-device infrastructure. Press Ctrl+C in the launcher terminal to remove the campus.

The launcher fetches a pinned revision of [VisualNMS](https://github.com/weblab-network/visualnms) and pinned images. To monitor your own physical network, use the [standalone monitor](https://github.com/weblab-network/visualnms/blob/main/docs/self-hosting.md).

[Serial circuits, maintenance access and verification](docs/demo.md) · [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY.md)
