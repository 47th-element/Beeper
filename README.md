# Beeper

Metal-detector style Wi-Fi tracker that works in Termux; scan nearby APs and clients, then home in on one with a live signal bar and a beep that speeds up as you get closer. It possibly works on Linux machines as well.

Inspired by the signal-tracking idea on the Flipper One. Useful for checking your own space (for example, an Airbnb stay) for hidden Wi-Fi cameras and unknown devices.

## Features

- Live scan of access points and clients, with signal strength, channel and ESSID
- Shows which AP each client is connected to, or what it is probing for
- Tracking with a signal bar and a beep that gets faster and higher-pitched as the signal strengthens
- Handles clients that aren't associated with an AP by hopping channels and showing the current channel live

## Requirements

- Rooted Android device (or a Linux machine)
- A Wi-Fi adapter and driver that support **monitor mode**, most likely the built-in WiFi chip in your phone will not have that, especially Mediatek devices. My setup involved compiling a custom kernel with a custom WiFi driver for an external WiFi adapter connected via OTG
- Python 3.6+, iproute2, play-audio, iw, tcpdump, tsu

## Install

Within Termux, run:
```
apt update && apt install root-repo
apt install python tcpdump iw iproute2 play-audio git tsu
git clone https://github.com/47th-element/Beeper
```

## Usage

Run the beeper.py script as root:

```
sudo python beeper.py
```

## Limitations

- If an unassociated device randomizes its MAC address when probing, it might become extremely difficult to track.
- Unassociated clients are heard slowly because the adapter listens on one channel at a time.


## Legal

Beeper only reads signal strength and MAC addresses from frames, not their contents. Use it on your own space and follow the laws where you live. Capturing other people's traffic may be regulated.

## License

MIT
