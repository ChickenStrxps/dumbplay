# DumbPlay hosting and implementation plan

Updated November 4, 2026. This is a development plan, not a deployment or a statement that the proposed features exist. Three independent planning assessments covered hosting economics and wake, streaming architecture, and Linux compatibility and operations. No hardware, power settings, game installations or streaming services were changed for this plan.

## Decision

Start with the existing Windows PC and make one remote party-game session reliable and easy for a friend to start. Spend nothing on hosting or hardware at this stage. If an already-owned spare x86 PC or laptop is available, pilot a dedicated Linux host for Jackbox. Otherwise retain manual power-on as the fallback.

The owner does not need to be at the keyboard once self-service startup is implemented and tested. The game host still needs power and a working graphical session. A VM on the main PC stops being available when that PC stops running. Running with the main PC off requires another physical host: an existing spare machine, a friend's machine, or hosted compute. Do not base the project on finding permanent free GPU cloud capacity.

No subscription does not mean zero electricity, internet or game costs. No purchase, trial subscription or paid driver is authorized by this plan.

## Hosting choices and power states

- **Existing Windows PC, powered and available:** first implementation target. Good existing hardware, no new equipment, but session/display sharing with the owner needs explicit limits.
- **Windows or Linux VM on that PC:** useful only for a demonstrated isolation requirement. Adds OS, storage, graphics and capture setup, and cannot solve main-PC-off availability. Defer it.
- **Existing spare Linux PC:** strongest route to independent Jackbox hosting without a hosting subscription. Confirm its exact hardware, native game build and encoder before selecting it. An ARM board is not interchangeable with an x86 PC.
- **Free cloud VM:** reject as the baseline. Oracle's current Always Free compute documentation lists small AMD micro and ARM A1 options, capacity constraints and potential reclamation of idle compute. That is not a dependable GPU gaming host. This is a conclusion about suitability, not a claim that every temporary free offer is impossible. [Oracle documentation](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
- **Paid GPU cloud or new hardware:** revisit only if the existing-machine routes fail and the owner chooses a budget.

Sleeping, shut down while plugged in, and unplugged are different states. Wake-on-LAN may help with the first two depending on firmware, Ethernet and OS settings. It cannot make an unplugged PC run. Tailscale cannot wake the device on which Tailscale itself is stopped; a powered device on the home network must send the packet. Inventory an existing router/NAS/spare device before considering a relay purchase. Test this specific ASUS motherboard and Realtek NIC rather than assuming wake works. [Tailscale wake guide](https://tailscale.com/blog/wake-on-lan-tailscale-upsnap), [ASUS setup](https://www.asus.com/us/support/faq/1045950/), [Windows wake behavior](https://learn.microsoft.com/en-us/troubleshoot/windows-client/deployment/wake-on-lan-feature)

If the game host and any wake relay are unavailable, the friend must see an honest offline message. A stable public page cannot itself supply missing home hardware.

## Current implementation and evidence

The existing source is a Windows prototype. `server.py` uses `PrintWindow` JPEG capture, roughly five outgoing frames per second, six short `PostMessage` keyboard presses, and optional external process-loopback audio. Browser gamepads map to those same menu keys; they do not provide a virtual Xbox controller, held buttons, analog sticks or triggers. Audio and pictures have no shared playback clock.

The server binds to localhost and uses a random bearer token in its URL. Anyone holding it can view and control. There is no game catalog/launcher, account role separation, session ownership, durable address, supervision, Linux capture adapter or unattended recovery. The earlier separate Windows desktop attempt caused blank capture and monitor disruption; it is not a validated independent gaming seat.

Existing unit/headless browser checks establish prototype routes and menu mappings only. They do not establish phone/TV/Xbox playback, controller compatibility, low latency, or operation with monitors off. The prior live remote session also stalled during controls. Replacement streaming must pass real remote tests before being called ready.

## Scope: party games first, full games later

For Jackbox, the stream carries the shared screen and sound; players answer at jackbox.tv. Only lobby/menu navigation needs DumbPlay controls initially. This permits a useful first milestone without solving every virtual-controller problem. [Jackbox instructions](https://www.jackboxgames.com/how-to-play)

Streaming a PC game to an Xbox makes the Xbox a remote client. It does not add game crossplay, separate player seats, or a second game instance. Shared-screen/local-coop may use one instance. Independent network players generally need separate supported instances/accounts and potentially separate hosts. Simultaneous owner and friend play on one PC is a separate research requirement, not a first-phase promise.

## Proposed architecture

Keep the existing visual direction. DumbPlay should become the catalog, access and session interface over an established streaming backend. Select the backend with a small proof before rewriting capture/encoding or building a streaming protocol.

1. **Host agent:** local game allowlist, launch/stop, PID/window tracking, save locations, bounded logs, health and cleanup. Initially permit one active game. Browser requests select catalog IDs; they never supply arbitrary shell commands or executable paths.
2. **Session interface:** authenticated invitations, separate viewer/controller permissions, one controller lease, revocation, reconnect and explicit availability. Use states such as offline, starting, ready, playing, recovering and failed. Report game, capture, audio and network failures separately. Start/stop requests need deduplication so refresh cannot create duplicate games.
3. **Media backend:** evaluate Sunshine plus a browser bridge for Windows. Sunshine's own web UI is administration/pairing, not a browser game player. `moonlight-web-stream` is a candidate bridge; use it as an evaluation target, not a pinned dependency until installation, maintenance and actual clients pass. Keep administrative endpoints private. [Sunshine](https://app.lizardbyte.dev/Sunshine/), [browser bridge](https://github.com/MrCreativ3001/moonlight-web-stream)
4. **Input adapter:** menu-only keyboard navigation first; later support held button state, analog axes, triggers, controller assignment and release-all on disconnect. Assess the actual host input backend before promising full games.
5. **Transport:** a stable HTTPS page plus a tested media path. A page tunnel alone does not establish WebRTC connectivity. Test ICE/direct routing and relay requirements from the friend's network. If TURN is necessary, identify where it runs, bandwidth and costs; do not silently buy relay service. Compare any WebSocket fallback on that connection.

The browser bridge requires HTTPS for browser-controller use and is GPL-3.0 licensed. DumbPlay's MIT license does not replace a backend's license. Assess integration/distribution obligations before bundling or copying third-party code. Sunshine's current setup docs describe an optional paid Virtual HID Driver and a limited ViGEmBus fallback; ViGEmBus has reached end of life. A maintained free Windows virtual-controller solution is therefore an unresolved selection task, not an assumed feature. [Sunshine setup](https://docs.lizardbyte.dev/projects/sunshine/latest/md_docs_2getting__started.html), [ViGEmBus end of life](https://docs.nefarius.at/projects/ViGEm/End-of-Life/)

## Delivery sequence

### 0. Establish a repeatable host baseline

Inventory the existing installation and host availability without changing BIOS, auto-login, display drivers or power policies. Record game executable/build, sign-in needs, saves and desired hosting windows. Preserve local runtime files outside the OneDrive source tree. Verify actual upload capacity from home to the friend's network.

Define a Windows hosting session explicitly. A boot service does not establish an interactive desktop capable of launching/capturing a game. Do not promise hosting while the owner uses the same desktop until tested. Avoid switching desktops or affecting physical monitors.

Exit: a documented start/stop procedure with game-only audio, no owner cursor interference, and reliable restoration after shutdown of the session.

### 1. Prove the media path

Evaluate one maintained-backend configuration using one party game. Begin at H.264 SDR 720p30 as a target to measure, not a requirement already met. Check sound, picture, menu input, reconnect, fullscreen and actual phone playback on another network. Measure dropped frames, CPU/GPU load and control-to-picture delay. Establish acceptable delay with the player before choosing higher resolution.

Exit: a 30-minute remote session without refresh, controls causing no playback pauses, reconnect restoring the same game, and physical monitors off without blanking/rearranging displays. Keep TV casting a separately tested client path.

### 2. Add friend-operated sessions

Implement the allowlisted catalog and host state machine, launch/stop/reconnect, ownership, controller lease, idle timeout and owner emergency stop. Preserve games briefly after client disconnect; release all held controls immediately. Restart an encoder independently of the game, with bounded retries. Keep saves separate from disposable session files.

Exit: the friend starts and finishes a real remote Jackbox round with nobody at the host keyboard. Twenty launch/stop cycles leave no owned game/encoder/tunnel processes behind. Test missing executable/window, helper crash, internet loss, repeated start requests and save persistence. Viewers cannot take control without permission.

### 3. Prove unattended availability and optional wake

Test reboot, sign-in, lock, display sleep/off and planned updates independently. Mark unsupported states visibly. Do not enable automatic login or change power/firmware settings as an incidental fix. Select an existing wake relay only if one is available, then test wake locally and remotely for each supported power state.

Exit: a documented boot-to-ready flow and accurate offline behavior. If remote wake is unavailable, retain manual power-on with self-service startup after the PC is ready.

### 4. Optional spare Linux pilot

Party Pack 11 officially lists native SteamOS/Linux support, 4 GB minimum RAM, 8 GB recommended RAM and 3 GB game storage. Obtain/test the native build; the existing Windows download proves nothing about Linux operation. Use a currently supported distribution and verify game libraries instead of installing the old distribution versions in the store minimums. [Official requirements](https://store.steampowered.com/app/3364070/The_Jackbox_Party_Pack_11/)

An existing x86 spare with 8 GB RAM and roughly 20–40 GB free beyond its OS is a planning candidate, not a measured streaming requirement or buying recommendation. Confirm rendering and hardware encoding. A headless setup still needs a working graphical/virtual display, capture and audio session. Evaluate Sunshine or Selkies as appropriate; the existing Win32 server cannot run unchanged. Selkies is a Linux browser-streaming candidate, not a Windows-host replacement. [Sunshine configuration](https://docs.lizardbyte.dev/projects/sunshine/latest/md_docs_2configuration.html), [Selkies](https://github.com/selkies-project/selkies)

Exit: repeat the remote round, reconnect, reboot, audio and unattended tests with the main PC shut down. Do not call the offload successful merely because Linux launches the game locally.

### 5. Xbox and broader game compatibility

Test the actual Xbox model and its current Edge version. Microsoft confirms Edge browsing and controller navigation on Xbox, but that does not establish the bridge's codecs, WebRTC, Gamepad API, fullscreen or audio behavior. Start with the tested H.264 profile; then investigate 1080p60 only if appropriate. A native Moonlight Xbox client is an optional fallback whose availability must be checked on the console. [Microsoft guide](https://www.microsoft.com/en-us/edge/learning-center/how-to-use-microsoft-edge-on-xbox), [Moonlight Xbox](https://github.com/TheElixZammuto/moonlight-xbox)

Maintain a per-game matrix: host OS/build, launcher, capture, audio, controller mapping, local-coop/network-player model, anti-cheat, remote latency and tested client. Proton is an optional compatibility layer for Windows games on Linux, not universal support. Valve documents publisher configuration requirements for common anti-cheat systems and unsupported kernel anti-cheat. [Valve Proton documentation](https://partner.steamgames.com/doc/steamhardware/proton)

Exit: sustained play on the friend's real Xbox with button holds, axes, triggers, sound, fullscreen and reconnect tested. Action-game readiness requires measured latency on that connection and player acceptance. Local browser simulations do not satisfy this gate.

## Next implementation boundary

The next coding task is the phase-0 baseline and phase-1 backend proof, not a VM/cloud build or universal gaming rewrite. Missing inputs are whether spare hardware exists, its specs, the friend's Xbox model, and which second game should test full controls. These do not block the Windows-first plan.

DumbPlay remains a separate private repository. Public parent registration may disclose its name and URL, but must not copy private source or this plan into the public repository. The canonical local DumbManager folder currently has no commits or remote; preserve it rather than initializing/pushing its unrelated contents. Establish a verified parent checkout before updating its submodule reference.

## License and reading-copy lifecycle

MIT is the selected source license. It permits reuse, modification and distribution, including commercial copies, subject to preservation of its copyright/license notice. It does not require contributors to publish improvements and does not prevent rebranding. Keep third-party notices intact. [MIT text](https://opensource.org/license/mit)

`READ-THIS-THEN-DELETE.md` in the project root is a local, Git-ignored short reading copy. Retain it until the owner confirms they have read it, then delete only that file. Keep this detailed plan as the durable implementation reference. No timer or automatic read detection is assumed.
