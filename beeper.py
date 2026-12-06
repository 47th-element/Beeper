import atexit, math, os, re, shutil, struct, subprocess, sys, tempfile, threading, time, wave

def _quit_hook(t, v, tb):
    if issubclass(t, (KeyboardInterrupt, EOFError)):
        print("\nBye.")
    else:
        sys.__excepthook__(t, v, tb)

sys.excepthook = _quit_hook

if os.geteuid() != 0:
    sys.exit("Run as root (su).")

BAR = 20
G, Y, R, D, B, Z = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
REV = "\033[7m"

def run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""

def ask_int(prompt, lo, hi, default=None):
    while True:
        a = input(prompt).strip()
        if not a and default is not None:
            return default
        if a.isdigit() and lo <= int(a) <= hi:
            return int(a)
        print("Invalid choice.")

# ---- interface selection ----
def list_ifaces():
    res, cur = [], None
    for line in run(["iw", "dev"]).splitlines():
        line = line.strip()
        if line.startswith("Interface "):
            cur = [line.split()[1], "?"]
            res.append(cur)
        elif line.startswith("type ") and cur:
            cur[1] = line.split()[1]
    return res

ifs = list_ifaces()
if not ifs:
    iface = input("Interface name (Ctrl+C to quit): ").strip()
else:
    print("Interfaces:")
    for i, (n, t) in enumerate(ifs, 1):
        print(f"  {i}) {n} ({t})")
    default = next((i for i, (n, t) in enumerate(ifs, 1) if t == "monitor"), len(ifs))
    iface = ifs[ask_int(f"Pick interface [{default}] (Ctrl+C to quit): ", 1, len(ifs), default) - 1][0]

# ---- monitor mode check ----
if "type monitor" not in run(["iw", "dev", iface, "info"]):
    ans = input("Interface is not in monitor mode, set to monitor mode? (Y/n) ").strip().lower()
    if ans in ("", "y", "yes"):
        for cmd in (["ip", "link", "set", iface, "down"],
                    ["iw", "dev", iface, "set", "type", "monitor"],
                    ["ip", "link", "set", iface, "up"]):
            subprocess.run(cmd)
        if "type monitor" not in run(["iw", "dev", iface, "info"]):
            sys.exit("Failed to enable monitor mode. Check your driver.")
    else:
        sys.exit("Monitor mode is required. Exiting.")

# Ask the driver/regdomain which channels this card is permitted to
# use, Falls back to a conservative default set on any failure
_FALLBACK_24 = list(range(1, 12))
_FALLBACK_5 = [36, 40, 44, 48, 149, 153, 157, 161, 165]

def get_supported_channels(iface):
    chans_24, chans_5 = set(), set()
    try:
        info = run(["iw", "dev", iface, "info"])
        m = re.search(r"wiphy (\d+)", info)
        if m:
            phy = f"phy{m.group(1)}"
            text = run(["iw", "phy", phy, "info"])
            for line in text.splitlines():
                line = line.strip()
                if not line.startswith("*") or "MHz" not in line:
                    continue
                if "disabled" in line.lower():
                    continue
                cm = re.search(r"\*\s*(\d+)(?:\.\d+)?\s*MHz\s*\[(\d+)\]", line)
                if not cm:
                    continue
                freq, ch = int(cm.group(1)), int(cm.group(2))
                if 2400 <= freq <= 2500:
                    chans_24.add(ch)
                elif 5000 <= freq < 5900:
                    chans_5.add(ch)
    except Exception:
        pass
    if not chans_24:
        chans_24 = set(_FALLBACK_24)
    if not chans_5:
        chans_5 = set(_FALLBACK_5)
    return sorted(chans_24), sorted(chans_5)

CHANS_24, CHANS_5 = get_supported_channels(iface)

CHANS = list(CHANS_24)
if input("Also scan 5 GHz? (y/N) ").strip().lower() in ("y", "yes"):
    CHANS += CHANS_5

# ---- beep files (created once, reused afterwards) ----
TMP = os.path.join(tempfile.gettempdir(), "wt_beeps")
os.makedirs(TMP, exist_ok=True)
PITCHES = range(500, 1350, 50)

def beep_path(freq):
    return f"{TMP}/beep{freq}.wav"

def make_beep(freq):
    path = beep_path(freq)
    if os.path.exists(path):
        return
    rate, n = 22050, int(22050 * 0.05)
    tmp = path + ".part"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
            for i in range(n)))
    os.replace(tmp, path)

for f in PITCHES:
    make_beep(f)

def beep(freq):
    freq = max(500, min(1300, int(freq // 50 * 50)))
    try:
        p = subprocess.Popen(["play-audio", beep_path(freq)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        return
    threading.Thread(target=p.wait, daemon=True).start()

# ---- state ----
stats = {}    # mac -> {rssi, n, ch, locked, bssid, seen, probe}
ssids = {}    # bssid -> essid
aps = set()
track = {"mac": None, "hist": [], "seen": 0.0, "heard_ch": None, "n": 0}

# ---- channel handling ----
chan_lock = threading.Lock()
cur_ch = [0]
hop_on = threading.Event()
hop_dwell = [0.4]

def setchan(c, only_if_hopping=False):
    with chan_lock:
        if only_if_hopping and not hop_on.is_set():
            return False
        try:
            r = subprocess.run(["iw", "dev", iface, "set", "channel", str(c)],
                               capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                cur_ch[0] = c
                return True
        except Exception:
            pass
        return False

def hop():
    while True:
        if not hop_on.is_set():
            time.sleep(0.1)
            continue
        for c in CHANS:
            if not hop_on.is_set():
                break
            ok = setchan(c, True)
            if not ok:
                time.sleep(0.01)  # avoid a busy loop if every channel fails
                continue  # rejected by driver/regdomain -- move straight on
            end = time.time() + hop_dwell[0]
            while time.time() < end and hop_on.is_set():
                time.sleep(0.02)
            # while tracking a client: stay put as long as it keeps transmitting here
            while (hop_on.is_set() and track["mac"]
                   and time.time() - track["seen"] < 0.8):
                time.sleep(0.05)

threading.Thread(target=hop, daemon=True).start()

# ---- packet parsing ----
rssi_re = re.compile(r"(-\d+)\s*dBm signal")
freq_re = re.compile(r"\b(\d{4}) MHz")
pch_re = re.compile(r"\bCH: (\d+)")
addr_re = re.compile(r"\b(BSSID|DA|SA|RA|TA):([0-9a-f]{2}(?::[0-9a-f]{2}){5})", re.I)
ssid_re = re.compile(r"(?:Beacon|Probe Response) \(([^)]*)\)")
probe_re = re.compile(r"Probe Request \(([^)]*)\)")

def new_entry():
    return {"rssi": None, "n": 0, "ch": None, "locked": False,
            "bssid": None, "seen": 0.0, "probe": None}

def freq_to_ch(f):
    if f == 2484:
        return 14
    if 2412 <= f <= 2472:
        return (f - 2407) // 5
    if 5000 <= f < 5900:
        return (f - 5000) // 5
    return None

def is_multi(mac):
    return int(mac[:2], 16) & 1

def handle(line):
    r = rssi_re.search(line)
    if not r:
        return
    found = addr_re.findall(line)
    if not found:
        return
    order = [k.upper() for k, _ in found]
    d = {k.upper(): v.lower() for k, v in found}

    # who actually transmitted this frame
    if "TA" in d:
        tx = d["TA"]
    elif "SA" in d and order[:2] == ["DA", "BSSID"]:
        tx = d["BSSID"]                      # AP -> client
    elif "SA" in d:
        tx = d["SA"]
    else:
        return
    if is_multi(tx):
        return

    bssid = d.get("BSSID")
    if bssid and (bssid.startswith("ff:ff") or is_multi(bssid)):
        bssid = None

    m = ssid_re.search(line)
    if m and bssid:
        ssids[bssid] = m.group(1)
        aps.add(bssid)
    if bssid and tx == bssid:
        aps.add(bssid)

    now = time.time()
    s = stats.setdefault(tx, new_entry())
    s["rssi"], s["seen"] = int(r.group(1)), now
    s["n"] += 1

    pr = probe_re.search(line)
    if pr and pr.group(1):
        s["probe"] = pr.group(1)

    pm = pch_re.search(line)
    if pm:
        s["ch"] = int(pm.group(1))
        s["locked"] = True
    elif not s["locked"]:
        fm = freq_re.search(line)
        ch = freq_to_ch(int(fm.group(1))) if fm else None
        if ch:
            s["ch"] = ch

    # association: which AP is this client talking to?
    if bssid:
        if tx == bssid:
            da = d.get("DA")
            if (da and da != bssid and not is_multi(da) and da not in aps
                    and order[:2] == ["DA", "BSSID"]
                    and ("Data" in line or "QoS" in line)):
                stats.setdefault(da, new_entry())["bssid"] = bssid
        elif tx not in aps:
            s["bssid"] = bssid

    if tx == track["mac"]:
        track["hist"].append((now, s["rssi"]))
        del track["hist"][:-8]
        track["seen"] = now
        track["heard_ch"] = cur_ch[0]
        track["n"] += 1

# tcpdump in its own session so Ctrl+C doesn't kill it
tcp = subprocess.Popen(["tcpdump", "-i", iface, "-e", "-l", "-nn", "-s", "256"],
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       text=True, errors="replace", start_new_session=True)
atexit.register(lambda: tcp.terminate())

def reader():
    for line in tcp.stdout:
        try:
            handle(line)
        except Exception:
            pass

threading.Thread(target=reader, daemon=True).start()

# ---- display ----
def sigbar(r):
    if r is None:
        return D + "░" * 5 + Z
    t = max(0.0, min(1.0, (r + 90) / 60))
    n = round(t * 5)
    col = G if t >= 0.6 else Y if t >= 0.3 else R
    return col + "█" * n + D + "░" * (5 - n) + Z

def chan_of(mac):
    s = stats.get(mac, {})
    b = s.get("bssid")
    if b and stats.get(b, {}).get("ch"):
        return stats[b]["ch"]
    return s.get("ch")

def essid(mac):
    s = stats.get(mac, {})
    name = ssids.get(mac)
    if name is None and s.get("bssid"):
        name = ssids.get(s["bssid"])
    if name is None:
        return None
    return name or "<hidden>"

def rkey(s):
    return -(s["rssi"] if s["rssi"] is not None else -100)

def render(numbered):
    W = min(shutil.get_terminal_size((60, 30)).columns, 110)
    ew = max(8, W - 41)
    allx = list(stats.items())
    ap_list = sorted([x for x in allx if x[0] in aps], key=lambda x: rkey(x[1]))
    cl_list = sorted([x for x in allx if x[0] not in aps], key=lambda x: rkey(x[1]))
    counts = {}
    for _, s in cl_list:
        if s["bssid"]:
            counts[s["bssid"]] = counts.get(s["bssid"], 0) + 1

    items, out = [], []

    def row(mac, s, tail):
        items.append(mac)
        num = f"{len(items):>2}" if numbered else "  "
        ch = chan_of(mac)
        dbm = "--" if s["rssi"] is None else str(s["rssi"])
        return f"{num} {mac} {str(ch or '?'):>3} {dbm:>4} {sigbar(s['rssi'])} {tail}"

    rule = D + "─" * min(W, 60) + Z
    out.append(f"{B}APs{Z} {len(ap_list)}   {B}Clients{Z} {len(cl_list)}   "
               f"{D}iface {iface}  ch {cur_ch[0] or '-'}{Z}")
    out.append(rule)
    out.append(f"{B}ACCESS POINTS{Z}")
    out.append(D + f"{'#':>2} {'MAC':<17} {'CH':>3} {'dBm':>4} {'SIG':<5} {'CLI':>4} ESSID" + Z)
    for mac, s in ap_list:
        name = essid(mac) or "-"
        out.append(row(mac, s, f"{counts.get(mac, 0):>4} {name[:ew]}"))
    out.append("")
    out.append(f"{B}CLIENTS{Z}")
    out.append(D + f"{'#':>2} {'MAC':<17} {'CH':>3} {'dBm':>4} {'SIG':<5} {'PKT':>4} CONNECTED TO" + Z)
    for mac, s in cl_list:
        b = s["bssid"]
        if b:
            nm = (ssids.get(b) or "?") or "<hidden>"
            conn = f"{nm[:max(1, ew - 18)]} {b}"
        elif s["probe"]:
            conn = f"{D}probing: {s['probe'][:max(1, ew - 9)]}{Z}"
        else:
            conn = f"{D}not associated{Z}"
        out.append(row(mac, s, f"{s['n']:>4} {conn}"))
    if not cl_list:
        out.append(D + "   (none found yet)" + Z)
    return "\n".join(out), items

# ---- phases ----
def do_scan():
    hop_dwell[0] = 0.4
    hop_on.set()
    sys.stdout.write("\033[2J")
    try:
        while True:
            frame, _ = render(False)
            head = f"{B}Scanning{Z}  {D}Ctrl+C to stop and pick a target{Z}\n"
            sys.stdout.write("\033[H" + (head + frame).replace("\n", "\033[K\n") + "\033[K\033[J")
            sys.stdout.flush()
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    hop_on.clear()

def pick():
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()
    frame, items = render(True)
    print(frame + "\n")
    if not items:
        print("Nothing found yet.")
    while True:
        a = input("Target number (s = scan again, q = quit): ").strip().lower()
        if a == "q":
            sys.exit(0)
        if a == "s":
            return None
        if a.isdigit() and 1 <= int(a) <= len(items):
            return items[int(a) - 1]
        print("Invalid choice.")

def chan_text(c, heard):
    txt = f"{c}"
    if c == heard:
        return REV + G + f" {txt} " + Z
    return REV + f" {txt} " + Z

def do_track(mac):
    s = stats[mac]
    # a client with no known AP probes on every channel, so it can't be pinned to one
    hopping = mac not in aps and not s.get("bssid")
    kind = "AP" if mac in aps else "client"
    b = s.get("bssid")

    hop_on.clear()
    with chan_lock:
        pass
    ch = None
    tuned = True
    if not hopping:
        ch = chan_of(mac)
        if not ch:
            print("Error: could not determine this target's channel.")
            time.sleep(2)
            return
        tuned = setchan(ch)
    track.update(mac=mac, hist=[], seen=0.0, heard_ch=None, n=0)
    if hopping:
        hop_dwell[0] = 0.3
        hop_on.set()

    sys.stdout.write("\033[2J\033[H")
    stale = 10.0 if hopping else 3.0
    next_beep, last_n = 0.0, 0
    try:
        while True:
            now = time.time()
            lines = [f"{B}Tracking{Z} {mac}  ({kind})"]
            if mac in aps:
                lines.append(f"  ESSID    {essid(mac) or '-'}")
            elif b:
                lines.append(f"  Connected to {ssids.get(b) or '?'}  {b}")
            elif s.get("probe"):
                lines.append(f"  Probing for '{s['probe']}'")
            else:
                lines.append("  Not connected")
            if hopping:
                heard = track["heard_ch"]
                tail = f"   {D}last heard on ch {heard}{Z}" if heard else ""
                lines.append(f"  Channel  {chan_text(cur_ch[0], heard)}{tail}")
            else:
                note = "" if tuned else f"   {R}(unexpected error happened){Z}"
                lines.append(f"  Channel  {ch}{note}")
            lines.append(D + "  Ctrl+C to go back" + Z)
            lines.append("")

            h = [r for t, r in list(track["hist"]) if now - t < stale]
            if h:
                avg = sum(h) / len(h)
                t = max(0.0, min(1.0, (avg + 90) / 60))
                n = int(t * BAR)
                col = G if t >= 0.6 else Y if t >= 0.3 else R
                age = f"  {D}{now - track['seen']:.0f}s ago{Z}" if hopping else ""
                lines.append(f"[{col}{'█' * n}{Z}{D}{'░' * (BAR - n)}{Z}] "
                             f"{int(t * 100):>3}%  {avg:.0f} dBm{age}")
                if hopping:
                    # sparse signal: beep on every new frame heard
                    if track["n"] != last_n and now >= next_beep:
                        beep(500 + 800 * t)
                        next_beep = now + 0.12
                    last_n = track["n"]
                elif now >= next_beep:
                    beep(500 + 800 * t)
                    next_beep = now + 1.0 - 0.9 * t
            else:
                lines.append(f"[{D}{'░' * BAR}{Z}] no signal")
                next_beep = 0.0

            sys.stdout.write("\033[H" + "".join(l + "\033[K\n" for l in lines))
            sys.stdout.flush()
            time.sleep(0.05)
    except KeyboardInterrupt:
        print()
    hop_on.clear()
    track["mac"] = None

# ---- main ----
try:
    while True:
        for s in list(stats.values()):
            s["n"] = 0
        do_scan()
        while True:
            mac = pick()
            if mac is None:
                break
            do_track(mac)
except KeyboardInterrupt:
    print("\nBye.")
