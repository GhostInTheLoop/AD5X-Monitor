# AD5X Monitor

## Before you start
1. On the printer: **Settings → Network → LAN Mode**, turn it on, and note the **serial number**
   (with its `SN` prefix) and the **8-digit check code**.
2. Give the printer a fixed IP (a DHCP reservation on your router).

## Configuration
| Option | Meaning |
|---|---|
| Printer IP address | The printer's LAN address |
| Serial number / Check code | From the LAN Mode screen. The check code is the printer's only LAN credential: keep it private |
| Read-only | Disables every control and leaves monitoring only |
| Poll interval | Seconds between status queries (2-60) |
| Max nozzle / bed | Upper limits for temperature targets; set them for your printer |

Start the add-on, then open **AD5X** in the sidebar.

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
