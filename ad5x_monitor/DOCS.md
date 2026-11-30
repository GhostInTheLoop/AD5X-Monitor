# AD5X Monitor

## Before you start
1. On the printer: **Settings → Network → LAN Mode**, turn it on, and note the **8-digit check code**.
2. Either give the printer a fixed IP (a DHCP reservation on your router) and enter it below, or let the
   add-on find it (see *Finding the printer*).

## Configuration
| Option | Meaning |
|---|---|
| Check code | From the LAN Mode screen. It is the printer's only LAN credential: keep it private |
| Printer IP address | Optional. Leave empty to find the printer automatically |
| Serial number | Optional. Read from the printer when empty; if set, only a printer with exactly this serial is accepted |
| Network to scan | Optional private range to search when the IP is empty, e.g. `192.168.1.0/24` |
| Read-only | Disables every control and leaves monitoring only |
| Poll interval | Seconds between status queries (2-60) |
| Max nozzle / bed | Upper limits for temperature targets; set them for your printer |

Start the add-on, then open **AD5X** in the sidebar.

## Finding the printer
If the IP address is empty, the add-on asks the network for the printer when it starts, and again later if
the printer's address changes (it follows the printer by its serial number). The add-on runs in an isolated
container, so ordinary broadcast discovery usually cannot reach your LAN from inside it. Set **Network to
scan** (for example `192.168.1.0/24`) and it will ask every address in that range directly. Only private
ranges up to a /22 are accepted. The log lists what was found, for example
`Found AD5X 'name' at 192.168.1.50`.

If you set the printer's IP address but not its serial number, the add-on reads the serial number from the
printer directly over its control port (8899). This briefly logs in and out of the printer's control session.

If more than one printer answers, set the IP address or serial number to choose. **The most reliable setup
is to enter the printer's IP address and serial number yourself** (both are on the printer's LAN Mode and
network screens); discovery is only a convenience.

## Security
- The panel is served only through Home Assistant ingress. No port is published, and the add-on
  accepts connections only from Home Assistant's ingress proxy, so other add-ons cannot reach it.
- The panel is limited to Home Assistant **administrators**, because it can cancel prints and heat the
  nozzle. Use *Read-only* if you want a view-only panel.
- The serial number and check code are stored in the add-on options and are never sent to the browser.
- Cancelling and starting a print need explicit confirmation, and temperatures are range-checked.
- The add-on process runs as an unprivileged user.

## Notes
- It uses the same local printer API as the *FlashForge* Home Assistant integration, and can run alongside it.
  The printer may allow only a limited number of simultaneous clients, so if the printer's own app or slicer
  preview stops connecting while the panel is open, close the panel or raise the poll interval.
- Starting prints is not supported for Creator 5 series printers (monitoring works).

## Reading the log
A healthy start shows `Connected to the printer: AD5X 'name' (firmware ...)`. After that the log is quiet
until something changes: `Lost connection to the printer: ...` and later `Reconnected to the printer: ...`.
`Cannot connect to the printer: ...` at start-up gives the reason (for example a wrong check code or LAN Mode
being off). Serial numbers and check codes are never written to the log.
