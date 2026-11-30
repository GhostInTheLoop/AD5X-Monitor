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

## Upload and print
Use **Upload…** in the **Files** card, or drop a file on it. Supported files: sliced `.3mf` (one plate),
`.gcode` and `.gx`, up to 250 MB. The file is first held briefly in the add-on's temporary storage (removed after
sending, when you cancel, after an hour, or when the add-on stops), and its details are shown. For a 3MF you
see the print time, weight, layers and any slicer warnings, then assign each colour to a loaded filament slot
(the best match is pre-selected). Nothing goes to the printer until you confirm, and you can send without
starting the print.

It is refused while a print is active, in read-only mode, and for Creator 5 series printers. Only file types
and names that pass the checks are accepted (names are cleaned; paths are never used).

## Editing filament slots
Click a slot in the **Filament** card to change its material and color label (AD5X and other printers with a
material station). This only changes the label shown on the printer and used to match colors; it never moves
filament. It is refused while a print is active and in read-only mode.

## Print alerts
The add-on can tell Home Assistant when a print **starts, pauses, resumes, finishes, is cancelled or fails**.
It does this with a Home Assistant *webhook*: it posts one small JSON message to a URL you choose, so it needs
no access to Home Assistant's API.

1. Create an automation with a **Webhook** trigger and copy its webhook ID (use a long random one; it acts
   like a password).
2. Paste that ID into **Alert webhook ID** in the add-on options and restart the add-on.
3. Example automation:

```yaml
alias: AD5X print finished
triggers:
  - trigger: webhook
    webhook_id: "paste-your-id-here"
    allowed_methods: [POST]
    local_only: true
conditions:
  - condition: template
    value_template: "{{ trigger.json.event in ['finished', 'failed'] }}"
actions:
  - action: notify.notify
    data:
      title: "{{ trigger.json.printer }}: {{ trigger.json.event }}"
      message: "{{ trigger.json.file }} ({{ trigger.json.progress | round(0) }}%)"
```

The message contains `event`, `state`, `printer`, `file`, `progress`, `layer`, `total_layers`, `elapsed_s`,
`time`, and `error_code` for failures. A print that is already running when the add-on starts is not announced,
only its end. Delivery is tried twice and failures are logged without the URL.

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
