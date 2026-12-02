# Run the VisualNMS campus demo

The optional demo creates a small ISP with eight FRR routers (including the emulated Internet upstream), four LL2S switches and five Alpine PCs on your Linux host. VisualNMS follows LLDP and CDP neighbors from R1 over SNMP and starts graphing live interface traffic. A hidden Frame Relay switch connects the three WAN routers. Forwarding, routing and discovery run on the local devices.

## Start the demo

Use a native Linux amd64 host or VM with rootful Docker Engine, its local Unix socket, and Docker's standard root user mapping. The launcher sets up the campus inside Linux network namespaces. On Debian 12 or a newer Debian/Ubuntu host with Docker Engine installed, run the following commands to install the host tools and load the kernel modules.

```sh
sudo apt-get install git make iproute2 iputils-ping util-linux snmp python3-aiohttp python3-asyncssh kmod
sudo modprobe tun
sudo modprobe openvswitch
sudo modprobe vrf
sudo make up
```

Leave the command running. After the launcher reports the viewer is ready, open [the campus map](http://127.0.0.1:18769/). First startup fetches three public images and waits for IS-IS and the switch tree to converge. The demo generates its own read-only SNMP community and inventory for each run.

`sudo make demo` starts the same campus. For a different port, use `sudo make demo DEMO_PORT=18770`. For a remote Linux host, forward the port with `ssh -N -L 18769:127.0.0.1:18769 user@your-host` and open the same URL locally. Press **Ctrl+C in the launcher terminal** to remove this run's containers, volumes, network and temporary files. The cached images can be reused for the next run. For physical devices, build the [standalone VisualNMS monitor](https://github.com/weblab-network/visualnms).

For a build ahead of time, run `make build` with Docker access. That caches the pinned VisualNMS runtime, fetches the three demo images and builds local FRR/LL2S image layers with the SSH and Telnet server packages. Allow Internet access for the first image build. Use `make demo-images` to prepare only the demo dependencies. The demo launcher runs on the Linux host so it can enter the disposable device namespaces. The browser-facing viewer serves on loopback as the unprivileged nobody user. Docker Desktop and remote Docker daemons cannot supply these same host namespaces.

## Open a device terminal

When the map appears, run `sudo make demo-login` in a second terminal on the host. It shows the current access mode and the username and password for that mode. For a custom port use `sudo make demo-login DEMO_PORT=18770`.

Select a router or switch in the web UI and choose **SSH** or **Telnet**. Sign in with the displayed credentials. SSH checks the device key enrolled for this run. Both protocols connect through the device's management IP inside the demo network. Try `show version` in either terminal.

### Visitor and maintenance access

The demo starts in **read-only** mode. The visitor account offers a limited set of operational `show` commands. Type `help` to list the available commands for the current device. Share this account with people exploring the campus.

**Full** mode enables a separate maintenance login with native FRR or LL2S configuration commands. The visitor account keeps its read-only permissions. Use `sudo make demo-login ROLE=observer` to retrieve the visitor login in either mode. To start directly in maintenance mode, use `sudo make demo DEMO_ACCESS=full` or `sudo make up DEMO_ACCESS=full`. Both launch commands also accept `DEMO_ACCESS=read-only`.

To change a running campus, run `sudo make demo-access MODE=full`, then `sudo make demo-login` to retrieve the maintenance login. When finished, run `sudo make demo-access MODE=read-only`. This closes existing maintenance sessions and disables the maintenance login. The topology and device configuration survive the mode change. For an alternate port add `DEMO_PORT=18770` to each command. The launcher generates credentials for each new campus and removes them at shutdown.

LL2S holds one native configuration lock per switch. In full mode, close the first maintenance session before opening a second one on that switch. Exiting the native CLI ends the device login.

To check the terminals with Playwright, leave the demo running and run `sudo env PLAYWRIGHT_MODULE=/path/to/node_modules/playwright node lab/frame_relay/terminal_smoke.cjs --mode read-only` on the host with Chromium installed for Playwright. For maintenance mode, close any sessions on SW1 and use `--mode full`. The check signs into R1 and SW1 over each protocol, checks the active permissions, runs `show version` and closes the sessions. Add `--all-devices` to cover every router and switch. Set `VISUALNMS_URL` in the same `env` command for a custom loopback port.

## Explore the map

- The initial physical view discovers **12 infrastructure devices and 16 links** in the ISP, or **10 devices and 14 links** in the classic campus. Turn on **Interfaces** to see both ends of each link. Select a link to graph its IF-MIB counters.
- Select **R1**, **R2** or **R3** in **Devices** to see ANSI Annex D LMI enquiries and replies, each local DLCI and its directional frame counters. Select the R1–R2 link to see DLCI 120 at R1 and DLCI 110 at R2.
- Turn on **Logical layer** for five customer attachments and three local VRF instances. The demo enriches the SNMP map with interface and VRF evidence from its Linux routers.
- **Classic ports** shows 26 map objects and 30 connections in the ISP. The classic campus reproduces the original 24 objects and 28 connections. Six of its leaves represent enabled switch interfaces where no neighbor was discovered. Each leaf includes the original port label and the corresponding LL2S interface.

Each WAN router has a Linux `serial0` Frame Relay interface with two local DLCIs. A raw pseudo-terminal models each serial access line. Both ends encode and check HDLC flags, bit stuffing and a 16-bit FCS. Q.922 data frames and ANSI Annex D LMI messages travel over the same line. This software transport models framing and forwarding without a hardware clock or specified baud rate. The Frame Relay switch translates the DLCIs for each PVC. Use `show interface serial0` in the observer CLI to inspect the shared line. Each DLCI delivers Ethernet payloads to its own TAP (`eth1` or `eth2`), so LLDP and the IF-MIB graph distinguish the two neighbors. FRR uses these logical interfaces, runs IS-IS and advertises its loopback. The switches run RSTP across VLANs 39, 49 and 100. [RFC 2427 Ethernet encapsulation](https://www.rfc-editor.org/rfc/rfc2427.html#section-4.2)

## Explore ISP routing

The default preset extends the classic campus in two places.

| Link | Protocol and role |
| --- | --- |
| R1 `serial1` ↔ R7 `serial0` | Point-to-point HDLC. Each end borrows its loopback (/32), 10.0.0.1 and 10.0.0.7 respectively. The endpoints exchange CDP over the serial line. Each SNMP agent exposes the neighbor it actually hears. |
| R7 `eth1` ↔ Internet `eth1` | eBGP between ISP AS 64496 and transit AS 64497. The ISP exports the VPS customer prefix, 10.89.1.0/24. Transit exports its test service, 198.18.0.53/32. Both peers apply inbound and outbound prefix lists. |

R1 reflects iBGP routes between R2, R3 and the border router R7. In R2's observer terminal, run `show bgp summary` and `show bgp ipv4 unicast` to see the transit route. On R1, use `show interface serial1` to inspect the separate HDLC link. On the Internet node, the customer prefix has AS path 64496. The service and routing peers run entirely within the demo.

To start the original campus, run `sudo make demo DEMO_TOPOLOGY=classic`. Use the same variable for the verifier or browser checks when testing the classic preset. The launcher retains the three original Frame Relay PVCs in both presets.

## Images and architecture

The launcher uses pinned public image digests for Weblab FRR 10.7.1-wl1 with LLDP/SNMP, LL2S 0.2.0-ovs-rstp1 and Alpine 3.23. Subsequent launches can run offline once the pinned monitor revision, images and local SSH/Telnet layers are cached. The distributed FRR and LL2S digests are Linux amd64. For an ARM64 experiment, first build the native Weblab FRR and LL2S variants on the target host, then supply their local tags. The full campus has been tested on native amd64. [Weblab's ARM64 build guide](https://github.com/weblab-network/weblab/blob/main/docs/arm64.md)

```sh
sudo env DEMO_FRR_IMAGE=weblab-frr:10.7.1-wl1-arm64 \
  DEMO_LL2S_IMAGE=ll2s:0.2.0-ovs-rstp1-arm64 make demo
```

## Verify protocol recovery

With the prerequisites installed, run the protocol checks against a separate disposable campus. The launcher fetches and uses the same pinned images.

```sh
sudo /usr/bin/python3 lab/frame_relay/demo.py --verify
```

The verifier tests all six WAN paths and the Linux forwarding tables. It withdraws the R1–R2 cross-connect and checks that the other two PVCs forward independently with LMI up. It then pauses R1 and checks that R2 and R3 keep their mutual PVC active and exchange packets. It stops and restarts the Frame Relay switch, checks LMI withdrawal and IS-IS recovery, and removes the instance after the final forwarding test.
