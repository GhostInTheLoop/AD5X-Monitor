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
| Bed cooled alert | Temperature (°C) the bed must drop to after a print for the `cooled` alert (default 40) |
| Stalled print alert | Minutes without progress before the `stalled` alert (default 20) |
| Theme | **Dark** (the default), **Light**, or **Auto** (follows the device's light or dark setting) |
| Progress pictures | A camera picture every this many minutes during a print (5 to 120; **0 = off**, the default). See "Progress pictures" below |
| Slicer export folder | Folder (read-only) your slicer saves sliced files into (default `/share/orcaslicer`); empty turns it off |
| Slicer web address | Optional address of your slicer's web page, shown as an **Open OrcaSlicer** link |
| Low spool alert | Grams at or below which the spool in use counts as low (default 50, 0 = off) |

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

## Seeing what is printed
The job card has a preview that follows the print. Without a camera there are three views (buttons under it):

- **3D** and **Top**: a drawing of the sliced toolpath. The finished layers are drawn in the colors of the filament
  you assigned, and the layers still to come are a faint outline. It updates as the layer number advances.
- **Model**: the model's own thumbnail, dimmed above the current layer so it "fills up" as the print grows.

The drawings are made from the G-code, which the printer cannot give back, so they exist only for files you send
through **Upload**. Prints started any other way show the thumbnail view. The upload dialog also shows the sliced
3MF's preview picture before you send.

Details and limits: G-code is read as plain text and never run, up to 80 MB and 60 seconds; very tall or detailed
files are thinned (every few layers, the true layer count is kept); arcs are drawn as curves; the drawing is used
only if its layer count matches what the printer reports. The last 20 drawings are kept in the add-on's persistent storage.
Supports multi-color files; the drawing is a visual aid, not a measurement.

## From your slicer
If you slice with OrcaSlicer in its own add-on (or any slicer that can save into a shared folder), sliced files saved
into the **Slicer export folder** (default `/share/orcaslicer`) appear under **From your slicer** in the Files card.
**Send…** opens the same review dialog as an upload (preview, colors mapped to slots, spool check), and nothing reaches
the printer until you confirm.

- The folder is mounted **read-only**: this add-on never writes to or deletes from it, so your exported files stay put.
- Only plain `.3mf`, `.gcode` and `.gx` files directly in the folder are offered, up to the upload size limit. Links,
  sub-folders, hidden files and unreadable files are ignored. Set the option empty to turn this off.
- Set **Slicer web address** (for example `https://homeassistant.local:3001`) to add an **Open OrcaSlicer** link that
  opens the slicer in a new tab. Only plain `http://` or `https://` addresses are accepted.

## Spools (filament inventory)
The **Spools** card is a small built-in filament inventory, so you do not need a separate spool-tracking service.

- **Add spool** records the material (pick from the list, or **Other…**), color, brand, how much was on it (the *full* weight),
  how much is left, and optionally **Bought at**: a link to where you bought it. The link is shown on the spool
  ("Bought at example.com") and opens in a new tab; only plain `http://` or `https://` links are accepted.
- Pick **In slot N** to say which spool is loaded in which material-station slot. The printer cannot tell which
  physical spool is in a slot, so this is up to you. Each slot in the **Filament** card then shows that spool's
  remaining grams, and a note appears if the spool's material differs from the slot's.
- When a print ends, the grams it used are taken off the spool in each slot it used. For a print you started from
  this panel (Upload, or **Print…** on a file in the list), the app knows how many grams each color uses (from the
  sliced 3MF or the printer's file list) and which slot each color went to: a finished print uses the full amount,
  a cancelled or failed one the part that was printed. For a print started any other way (from the printer or a
  slicer) the slot mapping is unknown, so the printer's own "used so far" estimate is taken off the spool in the
  slot that was feeding the print last. The send / start dialogs warn when a spool has less than the file needs.
- All of this is an **estimate**. Use **Edit** to correct a spool's weight whenever you weigh it.
- **Archive** keeps a finished spool's record without listing it as loaded; **Delete** removes it. **Export** and
  **Import** move the list as a JSON file (this is the app's own format, not Spoolman's).
- When a spool drops to the **Low spool alert** weight (default 50 g, 0 turns it off) a `spool_low` alert is sent
  once (see Print alerts); it can warn again after you correct the weight.

**Backups.** The add-on keeps rolling copies of the spool list so a bad moment never costs you all of it:
- Before the list is overwritten it saves a copy of the previous version, at most every 10 minutes, and **always**
  before something destructive (deleting a spool, importing over the list, or restoring). The newest 10 copies are kept
  in `/data/ffdash/backups`. A damaged file is never copied over a good backup.
- If the spool file is ever damaged or missing, the add-on restores the newest good backup by itself, says so in a
  notice on the Spools card and in the log, and keeps the damaged file as `spools.json.corrupt`. Anything changed since
  that backup may be missing.
- To go back by hand, click **Backups…**, choose a copy (shown with its date and how many spools it holds) and
  **Restore selected**. Your current list is backed up first, so a restore can itself be undone.
- Backups cover the spool list only (not print history or drawings) and live in the same storage as the spools, so they
  protect against mistakes and damaged files but not against uninstalling the add-on. Use **Export**, or a Home
  Assistant backup that includes the add-on, for that.

The inventory is stored in the add-on's own persistent storage (`/data/ffdash`, readable only by the add-on) and is removed if you
uninstall the add-on. It tracks one printer and does not have a filament database, labels or an API.

## Print history
Every print that ends (finished, cancelled or failed) is added to the **Print history** card: when, file, result,
duration and estimated filament. The totals line sums them up. The temperature chart is also saved about once a
minute, so it is still there after a restart.

Both are stored in the add-on's own persistent storage (`/data/ffdash`), readable only by the add-on, and are removed
if you uninstall the add-on. File names are part of the history; **Clear** in the card empties the print list.
Filament weights are the printer's estimates, not measurements. The last 500 prints are kept.

**Temperature graph of a past print.** While a print runs, the app keeps the nozzle and bed temperature (and their targets) every
30 seconds, and saves them when the print ends. A history row that has one shows a **Temperatures** button that opens the
graph of that whole print: handy to see whether the bed held its temperature or the nozzle wandered. The newest 60 prints keep
a graph (a graph is a few kilobytes); **Clear** removes them with the list. Prints that ended before this version, and prints
shorter than a minute or two, have none. Very long prints (over about 10 hours) are thinned out, so the whole shape is still there.

**How accurate is the printer's time estimate?** Near the start of each print the app notes how long the printer says it will
take, and stores that with the print (history rows then show the real time with "est." beside it). Once you have 3 finished
prints with an estimate, the history card says how much longer or shorter your prints really take (the median of the last 30
finished prints, so one odd print does not skew it). With 5 or more, and a difference of 5% or more, the Job card also shows
when the running print will probably end "at your usual pace" next to the printer's own end time. Cancelled and failed prints
are not counted, and prints that were already well under way when the add-on started have no estimate.

## Cost of a print
Give each spool a **Price paid** (when you add or edit it) and every print is charged for the filament it used:
grams used x price / full spool weight. The cost appears on the history row, in the history summary, next to each
colour's grams in the **Send** dialog ("Needs about 340.0 g (£6.80)"), and in the spool's usage list.
- The cost is fixed when the print ends, so changing a spool's price later does not change past prints.
- The **Files** list shows an estimate for each file, marked `~` (for example `~£6.80`). It prices each colour from the spool
  loaded in the slot the file was sliced for, or else the average price of your other spools of the same material. It is a
  guess, because the slot is chosen when you start the print, and no figure is shown if a colour cannot be priced.
- While a print runs, the **Job** card shows `Est. cost ~...` under Progress. It uses the slots you picked when you started
  the print from this panel (otherwise the file's own slots) and shows nothing if a colour cannot be priced.
- A spool without a price adds nothing (it is not counted as free). A cancelled or failed print is charged for what it used.
- **Electricity** is optional: set **Electricity price per kWh** (in pence or cents, as on your bill: `29.9` for 29.9p) and **Printer average power (W)**
  in the options and each print also gets an electricity cost (hours x kW x price). It is an estimate from your average figure; a smart plug with
  power monitoring will tell you the real average. Leave either at 0 to leave electricity out.
- Set the **Currency symbol** in the options (default `£`; change it for another currency, for example `$` or `EUR`). All costs are estimates, in your own currency; nothing is converted.

## Deleting files from the printer (experimental)
Turn on **Delete files from the printer (experimental)** in the options and each file in the **Files** list gets a **Delete**
button. It is off by default because **no delete command is documented for this printer**, so this is a best effort:
- The app asks the printer to delete the file (it tries two forms of the command), then reads the printer's own file list.
  It says **"File deleted"** only if the file is really gone. If the printer ignores the command you are told so, and nothing
  is changed. (A "success" reply from the printer is not trusted, because it answers that to commands it does not understand.)
- It works only while the printer is idle, never during a print, and it asks you to confirm each time.
- Only names the printer itself listed are ever sent. Read-only mode turns it off.
- If it does not work on your printer, delete files on the printer's own screen. Please tell me what the log says: the lines
  `Delete attempt ...` show which command forms were tried and whether the file was still there afterwards.

## Read-only view for a wall display
The normal panel is only for Home Assistant administrators. To show the printer on a tablet or a wall display, or to let
someone look without being able to touch anything, turn on **Read-only view for a wall display**:
1. Set **Read-only view password** (8-128 characters) in the options. The view will not start without one.
2. Turn the option on, save and restart the add-on.
3. Under **Network** on the add-on's page, choose a host port for **8788/tcp** (for example 8788).
4. Open `http://<your Home Assistant address>:8788` in the display's browser and log in. It stays logged in.

It shows the same live status, files, history, spools and camera, with **every control switched off**: nothing can be paused,
cancelled, heated, uploaded, started, deleted or edited, whatever is clicked, and this is checked for every action the panel
has. It shares the one connection to the printer.
- It is reachable by anything on your network that knows the password. **Do not forward it to the internet.**
- It shows the printer's name, file names, print history, spool details and the camera picture to whoever logs in.
- It cannot be shown inside a Home Assistant dashboard card (browsers are told not to allow that for a separate address); open
  it directly in a browser, or use a kiosk app.

## If the camera does not show
The **Camera** card appears when the printer says it has a camera. If the picture cannot be opened, the card now says why
and has a **Try again** button (it does not keep retrying by itself). The same reason is written to the add-on log once, as
`Camera: ...`. What the messages mean:
- **The printer did not report a camera address**: the printer gave no address and says nothing about a camera. Check that the
  camera is plugged in and switched on in the printer's settings.
- **Could not connect to the camera**: nothing answered at the camera's address. The app uses the address the printer reports,
  or the usual one, `http://<printer address>:8080/?action=stream`, when the printer has a camera but gives none. Check the
  camera is on and that nothing else (a slicer or phone app) is holding it.
- **The camera accepted the connection but hung up without sending any video**: the printer's camera stream is often switched
  off until something asks for it (or it is busy recording, or another viewer has it). The app now asks the printer to start the
  stream by itself once when the picture first fails (not in the read-only view), and again each time you press **Try again**.
  If your printer takes pictures or time-lapse videos on its own screen, its camera works, and this is usually the cause. If
  it still hangs up, check that nothing else is using the camera (the printer's own camera view, a phone app) and whether the
  address opens in a browser on your computer.
- **Is your camera separate from the printer?** The app looks for the printer's own camera at the address above. A camera
  that is a separate device (for example a webcam on a small computer, or an IP camera) is not there: tell the app where it is
  with the option **Camera stream address**, for example `http://192.168.1.50:8080/?action=stream`. It must give a live
  **MJPEG** picture over plain `http`/`https`, without a user name or password in the address. Cameras that only offer RTSP or
  need a login are not supported. Test the address in a browser on your computer first: you should see live video.
- **Many printer cameras serve only one viewer at a time.** Anything else that connects at the same moment is hung up on or
  ignored. The app therefore opens **one** connection to the camera and shares it between everyone watching (several tabs, the
  read-only view, and the picture taken when a print ends), opens it when the first person arrives and lets go of it when the
  last one leaves. It also no longer "pings" the camera every few seconds to check it exists (it asks at most every ten
  minutes, and not at all when the printer says it has a camera). If you still see "hung up" while the printer's own screen or
  a phone app is showing the camera, that is the camera being busy with them: close them and press **Try again**.
- **Live video behind Home Assistant's panel.** Home Assistant's panel drops one detail from a video stream's headers (the
  `boundary=` part), and without it a browser cannot split the stream into pictures, so the live video used to stop after a
  fraction of a second even though it played fine on the read-only port. The page now reads the stream itself and cuts the
  pictures out, which does not need that header, so live video should play in the panel as well.
- **"Live video could not be played here, so this picture refreshes about three times a second"**: if the live video still cannot
  play (for example a browser or proxy that cuts a continuous stream off), the card shows the newest picture, refreshed about
  three times a second, from the same single connection to the camera, and says why. The read-only view on its own port (8788)
  plays live video without Home Assistant in between. Reload the page to try live video again.
- **Run camera tests**: the button next to the message tries the usual ways a printer camera can be reached and shows each
  result: whether ports 8080, 80 and 8554 answer, the live stream (twice, in two versions of the web protocol), a single
  picture, and the camera's own start page. Only the printer's own address (or the camera you configured) is contacted, the
  tests change nothing, and the same results are written to the add-on log as `Camera test: ...`. If a single picture works but
  the stream does not, tell me: I can show a refreshing picture instead of live video.
- **The camera answered with HTTP 404** or **not with a video stream**: something answered at that address but it is not the
  camera's video. Open the address in a browser on your computer to see what it is, and tell me.
- **The camera did not answer in time**: it is slow or busy; try again.
Only the printer's own address is ever contacted for the camera.

## A camera picture with each print
If the printer has a camera, the app takes one picture from it when a print ends (finished, cancelled or failed) and shows it
as a small thumbnail on that row of the **Print history**; click it to see it larger. It is best effort: no camera, a camera
that does not answer within a few seconds, or a picture that is not a normal JPEG simply means no thumbnail. Only the camera
address the printer itself reports is contacted. The newest 60 pictures are kept in the add-on's data folder (about 50-150 KB
each) and **Clear** on the history removes them too. They show whatever the camera sees, so think about that before sharing.
Time-lapse is not included.

## Progress pictures

Set **Progress pictures** in the add-on options to a number of minutes (5 to 120) and the app takes a camera picture that
often while a print is running, then keeps them with the print. A history row that has pictures shows a **Pictures** button: it
opens the newest picture with a slider to scrub back through how the print grew ("Picture 3 of 12 · 30 min into the print").

It is **off (0) by default**, because it uses the camera connection: many printer cameras serve only one viewer at a time, and I
cannot tell whether yours would disturb the printer's own time-lapse. Try 10 minutes on a print and check that the printer's
time-lapse still comes out. The pictures use the same single shared connection as the live view (so they never fight with it),
at most 48 are kept per print, and the newest 10 prints keep theirs (a picture is roughly 50 to 150 KB). If the camera does not
answer, that picture is simply skipped. **Clear** in the history card removes them.

## Export and weekly summary
Under **Print history**, two lines show the last 7 and the last 30 days: number of prints (and how many finished), print hours,
filament grams and cost. **Export CSV** downloads the whole history as `ad5x-prints.csv`, oldest first, with the columns
started, ended, file, result, duration (minutes), filament (g), filament cost, energy cost, total cost and error code.
Times are in UTC. The file opens in Excel, Numbers or Google Sheets. A file name that starts with `=`, `+`, `-` or `@` gets a
leading `'` so that a spreadsheet cannot run it as a formula. All figures are estimates.

## Print queue

Every file in the **Files** list has a **Queue** button next to **Print…**. It asks the same questions as printing (bed levelling,
and which filament slot each colour uses) and then adds the file to the **Print queue** card (up to 20 files; the card appears
once something is waiting). Queue as many as you like, even while the printer is busy, and use **Up**, **Down** and **Remove** to
arrange them.

**Nothing ever starts by itself.** When the printer is free, **Start next** shows the first file and, after you confirm that the
build plate is clear, starts it exactly as **Print…** would (the same checks, the same filament accounting). The file leaves the
queue only once the printer has accepted it; if the printer refuses, or the file has been deleted from the printer meanwhile, it
stays in the queue so that you can fix the cause or remove it. The slots chosen when you queued a file are used, so check that
the right spools are loaded before you start it. The queue is kept in the add-on's data folder and survives restarts; it is not
part of the backup file.

## Printing a file again
Every row in **Print history** has a **Print again** button. It opens the normal Start print dialog for that file with the
filament slots you used last time already selected (as long as those slots still hold filament), so you only confirm. The
slots are remembered for prints started from this panel; for others the file's own slots are offered. The file must still be
on the printer: otherwise upload it again from the Files card.

## Maintenance reminders
The **Maintenance** card keeps a list of jobs (clean the extruder, check the nozzle, lubricate the rails, check the belts)
and how many **print hours** may pass between them. The app adds up the time of every print that ends while it is running
(finished, cancelled or failed). A job turns **due soon** when little is left and **due** when its hours are used up.
- You mark a job **Done** yourself; the app never touches the printer. Use **Edit** to change a job or its interval,
  **Add job** for your own, and **Set hours...** to start from the hours your printer already has.
- The starting jobs and intervals are only suggestions; change them to match your printer and what its maker recommends.
- When a job becomes due you get one alert (`maintenance_due`, sent to the alert webhook and as the Home Assistant event
  `ad5x_monitor_maintenance_due`), and the sensors `sensor.ad5x_print_hours` and `binary_sensor.ad5x_maintenance_due` show it.
- The hours are counted from when you install this version. Prints made before that, or while the app was stopped, are not counted.

## Backup and restore

The **Backup** card (at the bottom of the page) has **Download backup**, which saves one file, `ad5x-monitor-backup.json`, with
your spools and their usage log, your maintenance jobs and hours, and your print history. Keep a copy somewhere safe (for
example before you reinstall the add-on or move to another Home Assistant).

**Restore…** reads such a file, checks all of it first, tells you what it holds (how many spools, jobs and prints) and only
changes anything after you confirm. Restoring **replaces** the current spools, maintenance jobs and print history with the
backup's; the current spool list is also saved as an automatic backup first (Spools → Backups…), but download a backup of the
current data first if you may want it back. A file that is damaged, from something else, or from a newer version of the app is
refused with a plain message and nothing is changed. Odd records inside an otherwise good file are skipped.

Not included: the camera pictures taken at the end of prints, the temperature graph, and the add-on options (Home Assistant
backs those up with the add-on). Restoring needs controls to be enabled, so it is not offered in the read-only view.

## Preheat and cool down
The **Preheat** buttons set the nozzle and bed for a material in one click: PLA 210/60, PETG 240/80, ABS 250/100,
TPU 225/50 (°C, nozzle/bed). They are capped by the **Maximum nozzle/bed** options and work only while the printer
is idle. **Cool down** turns both heaters off (also idle only; use Cancel to stop a print).

## Speed and fans
While a print is running you can change the **Speed**, **Part fan** and **Chamber fan** sliders. They are disabled
otherwise, because the printer ignores them. Changing one keeps the others (Z offset, speed, the other fan) as
they are. During the first two layers the printer's control library holds the fans at 0%, so fan changes in
that window have no effect.

## When the printer says "Printer rejected the command"
The printer refused something. The message now ends with the printer's own reason in brackets, for example
`Printer rejected the command (AD5X upload failed: printer response code=2, message=...)`. The same text is in the add-on log
as a warning from `flashforge...` just before it. If it does not make sense to you, send it to me with what you were doing.
Nothing is changed on the printer when it refuses.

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
The add-on can tell Home Assistant what is happening with a print. It does this with a Home Assistant *webhook*:
it posts one small JSON message to a URL you choose, so it needs no access to Home Assistant's API.

1. Create an automation with a **Webhook** trigger and copy its webhook ID (use a long random one; it acts
   like a password).
2. Paste that ID into **Alert webhook ID** in the add-on options and restart the add-on.
3. Use the `event` field to decide what to do. Events:

| `event` | Sent when | Extra fields |
|---|---|---|
| `started`, `paused`, `resumed` | the print changes state | |
| `finished`, `cancelled`, `failed` | the print ends | `filament_g`, and `error_code` for `failed` |
| `cooled` | after a print ended, the bed heater is off and the bed is at or below **Bed cooled alert** (default 40 °C): "safe to remove" | `bed_c`, `below_c`, `minutes` |
| `runout` | the filament slot that is feeding the print is empty, on two updates in a row | `slot`, `material`, `color` |
| `stalled` | the print says "printing" but neither progress nor layer has moved for **Stalled print alert** minutes (default 20) | `minutes` |
| `heater_lost` | while printing, the nozzle or the bed has stayed at least 25 °C under its target for 90 seconds (a failed heater, sensor or wire) | `heater` (`nozzle` or `bed`), `current_c`, `target_c`, `seconds` |
| `offline` | the printer was unreachable for 2 minutes during a print | `minutes`, last known `progress` and `file` |
| `reconnected` | it is reachable again after an `offline` alert | `minutes` |
| `spool_low` | a print ended and the spool in use is at or below the **Low spool alert** weight | `spool`, `slot`, `material`, `color`, `remaining_g`, `threshold_g`, `purchase_url` (the "Bought at" link, so a notification can offer a reorder) |

Every message also has `state`, `printer`, `file`, `progress`, `layer`, `total_layers`, `elapsed_s` and `time`.
Each alert is sent once per occurrence. A print that is already running when the add-on starts is not announced,
only its end. Delivery is tried twice and failures are logged without the URL.

How the new ones decide, and their limits:
- **cooled** waits for the next update after the print ends, stops waiting if the bed is heated again or a new
  print starts, and gives up after 4 hours. Set the temperature a little above your room temperature.
- **runout** uses the material station's per-slot filament sensor, so it needs a printer with a material station
  (AD5X). It ignores slots that are not feeding the print and one-off flickers.
- **stalled** only counts time in the "printing" state (not heating, paused or finished). A long layer that really
  does not move the progress for the whole period would also trigger it, so raise the minutes if you print
  something unusual.
- **heater_lost** only looks while the state is "printing" (heating up, pauses and cool-down do not count), and fires once until
  the heater has recovered. A fan blast or a layer change dips the temperature far less than 25 °C, so a real alert means
  the heater is not keeping up: check the printer.
- **offline** is only sent while a print is running; the add-on cannot tell *why* it lost the printer.

Example automation that notifies you about the important ones:

```yaml
alias: AD5X alerts
triggers:
  - trigger: webhook
    webhook_id: "paste-your-id-here"
    allowed_methods: [POST]
    local_only: true
conditions:
  - condition: template
    value_template: "{{ trigger.json.event in ['finished', 'failed', 'cooled', 'runout', 'stalled', 'heater_lost', 'offline'] }}"
actions:
  - action: notify.notify
    data:
      title: "{{ trigger.json.printer }}: {{ trigger.json.event }}"
      message: >-
        {% set e = trigger.json %}
        {% if e.event == 'cooled' %}Bed is {{ e.bed_c }} °C: safe to remove {{ e.file }}.
        {% elif e.event == 'runout' %}Slot {{ e.slot }} ({{ e.material }}) is empty.
        {% elif e.event == 'heater_lost' %}The {{ e.heater }} is at {{ e.current_c }} °C but should be {{ e.target_c }} °C.
        {% elif e.event == 'stalled' %}No progress for {{ e.minutes }} min at {{ e.progress | round(0) | int }}%.
        {% elif e.event == 'offline' %}Lost the printer for {{ e.minutes }} min during {{ e.file }}.
        {% else %}{{ e.file }} ({{ e.progress | round(0) | int }}%){% endif %}
```

## Home Assistant sensors and events
The add-on publishes the printer to Home Assistant, so you can put it on any dashboard and use it in automations without
setting anything up. Turn it off with the option **Home Assistant sensors and events**.

**Sensors** (all named `AD5X ...`):

| Entity | What it shows |
| --- | --- |
| `sensor.ad5x_status` | `ready`, `printing`, `paused`, `completed`, `error`, ... or `offline` (attributes: file, model, firmware, error code) |
| `sensor.ad5x_progress` | percent done while a job runs |
| `sensor.ad5x_current_file`, `sensor.ad5x_layer` | the file and layer (attribute: total layers) |
| `sensor.ad5x_nozzle_temperature`, `sensor.ad5x_bed_temperature` | current temperature (attribute: target) |
| `sensor.ad5x_elapsed_time`, `sensor.ad5x_time_remaining` | minutes |
| `sensor.ad5x_end_time` | estimated finish, as a timestamp (shows as "in 3 hours" on a dashboard) |
| `sensor.ad5x_print_hours`, `binary_sensor.ad5x_maintenance_due` | print hours counted by the app, and whether a maintenance job is due |
| `sensor.ad5x_slot_1` ... `_4` | the filament in each slot (attributes: colour, spool name, grams left, low) |
| `binary_sensor.ad5x_online`, `_printing`, `_problem`, `_spool_low` | on/off flags |

When the printer cannot be reached the sensors show `unavailable`; while the add-on is stopped they do too.

**Events** are fired for every print alert, named `ad5x_monitor_` plus the alert: `ad5x_monitor_started`, `_paused`,
`_resumed`, `_finished`, `_cancelled`, `_failed`, `_cooled`, `_runout`, `_stalled`, `_heater_lost`, `_offline`, `_reconnected`, `_spool_low`, `_maintenance_due`.
The event data is the same message the webhook receives (file, progress, layers, grams used ...). Example automation:

```yaml
trigger:
  - platform: event
    event_type: ad5x_monitor_finished
action:
  - service: notify.mobile_app_my_phone
    data:
      message: "Print finished: {{ trigger.event.data.file }}"
```

Notes:
- **Nothing can be controlled through this.** It only reports; pausing or cancelling is done in the panel.
- The sensors are created through Home Assistant's API, so they have no unique ID: you can use and show them, but you
  cannot rename them or change their icon in the Home Assistant interface, and they are not part of any device.
- Home Assistant forgets such sensors when it restarts. The add-on sends all of them again every minute, so they are back
  within a minute.
- The add-on asks for Home Assistant API access to do this. If the log says "does the add-on have Home Assistant API
  access?", reinstall or update the add-on so Home Assistant grants it.

## If saving is not working
Spools, print history, the saved chart and the 3D drawings are stored in the add-on's persistent storage. If it
cannot be written to, a red **"Saving is not working"** banner appears at the top of the panel and the add-on log
shows an error. Until it is fixed those things are only kept in memory and **will be lost when the add-on
restarts**. The first thing to try is restarting the add-on; if the banner comes back, send the log line to the
maintainer. Without a configured data folder (running outside Home Assistant) the Spools card says it is not saved.

## Security
- The panel is served only through Home Assistant ingress. No port is published, and the add-on
  accepts connections only from Home Assistant's ingress proxy, so other add-ons cannot reach it.
- The panel is limited to Home Assistant **administrators**, because it can cancel prints and heat the
  nozzle. Use *Read-only* if you want a view-only panel.
- The serial number and check code are stored in the add-on options and are never sent to the browser.
- Cancelling and starting a print need explicit confirmation, and temperatures are range-checked.
- Every request that changes something needs a custom header and a matching origin, and is refused if it is larger than 4 MB
  (only a file upload may be large). Every action is checked against read-only mode.
- If you turn on the read-only view, it is protected by its own password, and someone who is not logged in learns nothing
  about your setup. **It is plain HTTP**: the password and the login cookie cross your network unencrypted, so use it on a
  network you trust and never forward it to the internet. Logging out ends that session on the server, not just in the browser.
- The add-on process runs as an unprivileged user. On start-up the add-on hands its own data folder to that user, so it
  can save; if that is not possible it keeps running with more privileges rather than lose your data silently.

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
