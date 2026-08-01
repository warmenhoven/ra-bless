# ra-bless

Runs Dreamcast and other demanding cores at full speed in RetroArch on an
Apple TV, iPhone or iPad. You leave a small helper running on your computer;
RetroArch finds it by itself and asks for what it needs. Once a game is
running you can ignore the computer.

You need RetroArch already sideloaded on the device. Getting it there is a
separate job, documented elsewhere.

On an Apple TV this is the only option. On an iPhone or iPad you can use
StikDebug instead, which does the same job without a computer; StikDebug
cannot work on an Apple TV because it relies on a VPN app and tvOS does not
allow those.

It is new. It works, but tested on very few setups so far. `ra-blessd
--doctor` will tell you which piece is broken, and there is a
troubleshooting section at the end.

## Why it is needed

Apple has never let apps on these devices use a recompiler, which is how
demanding systems like Dreamcast reach full speed. Attaching a debugger has
always been the one way around that.

Until iOS and tvOS 26 the debugger only had to attach for a moment, and
tools could get away with connecting and immediately dropping off. Now it
has to write out the memory itself, so something has to stay and do real
work. That something is the helper.

## Install Python

Python 3.10 or newer.

The copy Apple ships on macOS at `/usr/bin/python3` is 3.9, which is too
old. Install a current one with `brew install python` or from python.org.
On Windows use the Microsoft Store or python.org, and tick "Add python.exe
to PATH". On Linux you almost certainly have one, and need `python3-venv`
if your distribution splits it out.

```
python3 --version          # Windows: py --version
```

If that says 3.9 on a Mac you are getting Apple's copy. Use the full path
to the new one below, such as `/opt/homebrew/bin/python3`.

## Install ra-bless

From the folder you cloned:

```
python3 -m venv ~/.local/share/ra-bless/venv
~/.local/share/ra-bless/venv/bin/pip install .
```

On Windows:

```
py -m venv $HOME\.ra-bless\venv
$HOME\.ra-bless\venv\Scripts\pip install .
```

That gives you two commands inside the venv: `ra-blessd` and
`pymobiledevice3`. Nothing needs activating if you use their full paths.
To save typing:

```
BLESS=~/.local/share/ra-bless/venv/bin              # macOS, Linux
$BLESS = "$HOME\.ra-bless\venv\Scripts"             # Windows PowerShell
```

## Start the tunnel

Needed after every restart of your computer. It wants administrator rights
because it creates a network connection to the device.

```
sudo $BLESS/pymobiledevice3 remote tunneld
```

Use plain `sudo`, not `sudo -i` or `su`. Those replace the `HOME`
environment variable with root's own. Both the tunnel and the helper find
pairing records by looking under `$HOME/.pymobiledevice3`, so the two have to
resolve it to the same place or they will not be talking about the same
device. Plain `sudo` still resolves to your account; the other two resolve to
`/var/root`, where the tunnel finds no pairing at all and reports no devices.
Anything you later set up to start at login has the same trap.

On Windows, open PowerShell as Administrator and run it without `sudo`.
Leave the window open. It prints status continually, which is normal.

## Pair with the device

Once per device, ever. The device and your computer must be on the same
network, not a guest network and not one with client isolation switched on.

Anything that connects to an unpaired device pairs with it on the spot, so
what differs between devices is only where you have to do something.

**iPhone and iPad.** Leave the tunnel running from the step above and plug
the device in with a cable. It puts up a **Trust** prompt, and tapping that
and entering the passcode is the whole pairing step — the tunnel was the
thing that asked. Then turn on **Settings → Privacy & Security → Developer
Mode**, which asks for a restart. That entry stays hidden until a computer
has connected to the device, so it appears only once you have trusted; there
is no point looking for it earlier.

Afterwards you can work over Wi-Fi, but the device has to be told to allow
it first. Xcode calls this "Connect via network"; to do it without Xcode,
run this while the cable is still attached, then unplug:

```
$BLESS/pymobiledevice3 lockdown wifi-connections --state on
```

**Apple TV.** tvOS never puts up a Trust prompt. It wants a PIN typed on the
computer instead, and since something has to be there to type it into, the
tunnel cannot do this one for you. Open **Settings → Remotes and Devices →
Remote App and Devices** on the TV, leave that screen up, and run this in a
second window:

```
$BLESS/pymobiledevice3 remote pair
```

A code appears on the TV. Type it at the `Enter PIN:` prompt.

Either way a pairing file lands in `~/.pymobiledevice3` and you never have
to do it again.

## Start the helper

In a second window:

```
$BLESS/ra-blessd
```

It prints the addresses it can be reached at:

```
[serve] advertising _ra-bless._tcp.local. on port 51820 at 10.0.1.5
```

One of those has to be on the same network as the device. Several will show
up if you use a VPN or run virtual machines, which is fine. If your firewall
asks about incoming connections, allow them; that is how RetroArch reaches
the helper. Leave this window open too.

## Play

Launch RetroArch. It contacts the helper straight away, so the exchange
happens before you even pick a game:

```
[serve] 10.0.1.42: asked to bless pid 431 of 'com.libetro.dist.RetroArch'
[serve] 10.0.1.42: device 1D9DBC71-..., opening debugserver
[serve] 10.0.1.42: attaching to pid 431
[bless] 960 pages (15.0 MB) at 0x12c000000 in 0.4s
[bless] app asked us to detach
[serve] 10.0.1.42: done, JIT should be live
```

The first time, the device asks whether RetroArch may find things on the
local network. Allow it. If you decline it stops asking, and the helper
never hears from RetroArch again.

Older devices have no `[bless] ... pages` line and go straight to detaching.
That is also success; they do not need blessing.

Now load a game. The helper has already disconnected. Leaving its window
open means the next launch is handled the same way.

## Day to day

Installing and pairing are one-time. The tunnel and the helper both need
starting again after your computer restarts. Both can be set to start at
login once you have seen them work by hand.

Restarting the device wipes its Developer Disk Image, which is what lets a
debugger attach at all. The helper notices and mounts one for you,
downloading it once (about 11 MB) if your computer has none. Xcode is not
required for this, on any platform.

Update RetroArch and the helper together. They check each other's protocol
version and will say so if one is too old, but only after you have updated
one of them.

## Troubleshooting

Start here. It reports each piece in turn:

```
$BLESS/ra-blessd --doctor
```

A healthy result:

```
pymobiledevice3: 10.3.0
pairing records:  /Users/you/.pymobiledevice3
tunneld:         running, 1 device(s)
  1D9DBC71-398C-4E1E-BD87-07AF69AC5DF8 at 10.0.1.42
```

**tunneld: NOT REACHABLE** — the tunnel is not running, or it exited. Check
that window.

**tunneld: running, but no devices** — pairing did not take, or the device
is asleep or on another network. Wake it and pair again. A sleeping iPhone
drops off the network in a way a mains-powered Apple TV does not. Also look
at the pairing path in the same output: if it says `/var/root/...` you
started the tunnel with `sudo -i` or `su`, and it is looking in the wrong
home folder.

**Nothing appears in the helper window when RetroArch starts** — RetroArch
cannot see the helper. Usually local network permission was declined:
on tvOS that is Settings → Apps → RetroArch, on iOS Settings → Privacy &
Security → Local Network. Otherwise the two are on different networks, or a
firewall is in the way.

**protocol mismatch** — RetroArch and the helper are different versions. The
message says which one to update.

**cannot tell which of these it is** — you have more than one paired device
and the helper could not work out which one called. Pass `--udid` with the
one you want.

**no Developer Disk Image is available for this device** — it found none
locally and could not download one. Check your internet connection; the
download comes from GitHub. Cached copies sit in `~/.ra-bless/ddi`, so
delete that folder if you suspect a bad one.

**The game still runs slowly** — check whether a `[bless] ... pages` line
appeared. If it went straight to detaching, your device never needed
blessing and the slowness is something else.

## How it works

A recompiler needs memory it can write to and also execute. On iOS and tvOS
26 and newer, memory only becomes executable after a debugger has written to
every page of it, one page at a time.

So RetroArch asks the helper over the network, the helper attaches to it as
a debugger through Apple's own developer tunnel, writes to each page, and
disconnects. RetroArch is left holding one pre-approved block of memory for
the rest of the session.

That last part is what changed. Older tools could attach for a moment and
drop off again; this has to stay connected and write out every page.

`ra_blessd.py` advertises the service and answers requests. `blessd.py`
speaks the debugger protocol. Neither hunts for your devices or polls
anything; RetroArch does the asking.

`test/run.sh` exercises `blessd.py` against a real debugserver using a small
C program that stands in for RetroArch. It needs Xcode and a booted
simulator, and takes the simulator's UDID as its argument.
