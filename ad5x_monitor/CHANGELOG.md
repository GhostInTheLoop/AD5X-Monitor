# Changelog

## 0.27.0
- **Live camera video that works behind Home Assistant's panel.** The cause is now known and reproduced: Home Assistant's panel
  sends the browser the video stream's content type without its `boundary=` part, and without it the browser cannot cut the
  stream into pictures, so the live video stopped after a fraction of a second (it worked on the read-only port, where nothing is in
  between). The page now reads the stream itself and cuts the pictures out from their lengths, which needs no header at all. I
  tested it through a proxy that behaves like Home Assistant's, where the old way failed and the new way plays.
- **A plainer fallback.** If live video still cannot play, the card shows the picture that refreshes about three times a second, says
  why in one sentence and points to the read-only port for live video. It no longer shows **Try again** or **Run camera tests**
  there (they stay for the case where there is no picture at all), and it no longer probes the camera before falling back.

## 0.26.0
- **A new look: the dark "control room" design.** The Job card now has a progress ring with the layer count inside it, and
  large Remaining and Elapsed times; the camera sits beside it when there is one; temperatures are big coloured numbers; every
  filament slot shows a bar of how much of its spool is left (amber when it is running low); and only the job buttons that can
  be used right now are shown. Everything else on the page is the same as before and works the same: spools, maintenance, print
  history (with graphs, pictures and estimates), the queue, files, backup, the camera fallbacks, the read-only view and every
  dialog. On a phone the cards stack.
- **New option: Theme.** **Dark** (the default), **Light**, or **Auto**, which follows your device's light or dark setting. The
  page is sent with its theme already applied, so it does not flash the wrong colours while loading.

## 0.25.0
- **Print queue.** A **Queue** button on every file adds it (with its bed-levelling choice and filament slots) to a new **Print
  queue** card; arrange the files with Up / Down / Remove. **Start next** starts the first one after you confirm that the plate is
  clear, using exactly the same checks as **Print…**; nothing starts by itself. A file leaves the queue only once the printer has
  accepted it. Up to 20 files; kept across restarts.

## 0.24.0
- **Progress pictures (optional).** The new option **Progress pictures (minutes)** takes a camera picture that often while a print
  runs and keeps them with the print; history rows get a **Pictures** button with a slider to scrub through them. It is off
  by default (0) because it uses the camera connection; the pictures share the live view's single connection, at most 48 are
  kept per print and the newest 10 prints keep theirs.

## 0.23.0
- **Temperature graph for each past print.** The nozzle and bed temperature (with their targets) are sampled every 30 seconds
  during a print and saved with it. History rows then have a **Temperatures** button that opens that print's graph. The newest 60
  prints keep one; Clear removes them with the list.

## 0.22.0
- **Estimate accuracy.** The app now notes the printer's time estimate at the start of each print and keeps it with the print.
  History rows show the real time with the estimate beside it; the history card says how much longer (or shorter) your finished
  prints really take than the printer says; and once there are enough prints, the Job card adds "(HH:MM at your usual pace)"
  next to the end time. Older prints have no estimate and are simply left out.

## 0.21.0
- **Backup and restore.** A new **Backup** card downloads one file with your spools (and their usage log), maintenance jobs and
  hours, and print history, and **Restore…** loads it back. The file is checked completely before anything changes, you are shown
  what it holds and asked to confirm, and the current spool list is backed up first. A damaged or foreign file changes nothing.
  Camera pictures and the temperature graph are not included.

## 0.20.0
- **New alert: `heater_lost`.** The existing `stalled` alert watches progress; this one watches the heaters. While a print is
  running, if the nozzle or the bed stays at least 25 °C under its target for 90 seconds, you get one alert (with the heater,
  its temperature and its target), and another only after it has recovered and failed again. Warm-up, pauses and a heater that
  is switched off never trigger it. It goes to the webhook and to Home Assistant as `ad5x_monitor_heater_lost`.

## 0.19.0
- **Not-enough-filament warning when you send or start a print.** The send and start dialogs already showed each colour's need next
  to its spool. They now also add up colours that share a slot (each can look fine alone while the spool still runs out) and show a
  clear "Not enough filament" line naming the slot, the colours, the grams needed and the grams left. It is a warning, not a block:
  the figures are estimates, and you can still send.

## 0.18.2
- **Camera: the fallback picture refreshes about three times a second** (it was once a second), so it looks much closer to live video
  when Home Assistant's proxy will not carry the continuous stream. Version 0.18.1's cleaner stream did not change that: the live
  video still ended after one or two pictures behind Home Assistant, though it plays when opened directly on the read-only port.

## 0.18.1
- **Camera: live video that survives Home Assistant's proxy.** Your own test showed the live video played when opened directly
  on the read-only port but was cut off after about 0.1 s behind Home Assistant. The app used to pass the camera's raw bytes
  straight on; now it cuts out each whole picture and sends it as its own part, with its own boundary and an exact length, and a
  viewer starts on the newest picture instead of part-way through one. A slow viewer skips whole pictures, never half of one.

## 0.18.0
- **Camera: a refreshing picture when live video will not play.** If the live video fails twice although the app can read the
  camera, the card falls back to a picture refreshed about once a second (same single connection), says what the app saw
  (how long and how much data, and who ended it), and **Try again** returns to live video.
- The camera check no longer opens a second connection (it collided with the shared one on a one-viewer camera); it uses the
  shared connection, and the camera tests take the camera back from the picture fallback first.

## 0.17.9
- **Camera: one shared connection, and far fewer probes.** The camera test showed the stream itself works but the camera
  serves one viewer at a time, and the app was getting in its own way: it asked the camera "are you there?" on every status
  update (every few seconds), and opened a separate connection for each viewer, snapshot and test. Now all viewers (tabs, the
  read-only view) share one connection, which is opened for the first viewer and closed when the last leaves; a snapshot
  reuses the live picture; the existence check runs at most every ten minutes and never when the printer reports a camera.

## 0.17.8
- **Run camera tests.** A button on the Camera card tries the usual ways to reach the camera (which ports answer, the live
  stream in two protocol versions, a single picture, the camera's start page) and lists what each one does, so a camera that
  will not stream can be understood. Read-only, contacts only the printer or the configured camera, and is also logged.

## 0.17.7
- **The camera card now asks the printer to start its camera stream.** A camera that accepts the connection but hangs up
  ("ServerDisconnectedError") is usually switched off until asked. The app sends the printer's own stream-start command once
  when the picture first fails, and again on **Try again** (never from the read-only view). The hang-up now has a plain
  explanation instead of an error name. Docs corrected: a printer that takes time-lapse pictures does have a working camera.

## 0.17.6
- "Printer rejected the command" now ends with the printer's own reason (taken from the warning the printer library logs
  when a command is refused), with the check code and serial number removed, instead of giving no clue.

## 0.17.5
- **Fixed: every change failed with "Content-Length required"** (delete, upload and send, pause, preheat, editing spools ...)
  since 0.17.1. Home Assistant's ingress sends request bodies without a declared length, and 0.17.1 refused those. The size
  limit (4 MB, except file uploads) now reads such a body up to the limit instead, so it works behind ingress and a request
  that is too large is still refused before anything happens.

## 0.17.4
- New option **Camera stream address**, for a camera that is not served by the printer itself (an AD5X has no camera of its
  own). It must be an http(s) MJPEG address without credentials; it is used for the live view and the picture taken when a
  print ends. The "could not connect" message now says which address (host and port only) was tried.

## 0.17.3
- **The camera card says why it cannot show a picture** (no address, cannot connect, HTTP error, not a video stream, too slow)
  instead of a broken image, has a **Try again** button and no longer retries every two seconds; the reason is logged once.
- When the printer reports a camera but no address, the usual one (`http://<printer>:8080/?action=stream`) is tried.

## 0.17.2
- **Electricity price is now entered in pence or cents**, the way it appears on a bill (`29.9` for 29.9p). It used to expect
  pounds (`0.299`) with a maximum of 10, so a normal value could not be saved. If you had already saved a value, check it.

## 0.17.1
Security review fixes:
- On a password-protected server (the read-only view), someone who was not logged in could read the settings (internal slicer
  address, electricity price, limits). Before logging in, only what the login screen needs is now sent.
- Logging out now ends the session on the server too; a copied login cookie no longer works after logout.
- A request body larger than 4 MB (except a file upload) is refused before it is read, and a body of unknown length is
  refused, so one request cannot fill the add-on's memory.
- The failed-login counter can no longer grow without limit.
- Files that were opened without being closed, and runtime checks written as `assert`, were tidied.

## 0.17.0
- **Read-only view for a wall display (optional, off by default).** A second copy of the panel on port 8788 with every control
  switched off, protected by its own password (required, 8-128 characters), sharing the one printer connection. Choose a host
  port for it under Network. Not for the internet; cannot be embedded in a Home Assistant card.

## 0.16.0
- **A camera picture with each print.** When a print ends, one picture is taken from the printer's camera (if it has one) and
  shown as a thumbnail on its row in the Print history. Best effort and bounded (a few seconds, size-limited, must be a real
  JPEG); the newest 60 are kept, and Clearing the history removes them. No time-lapse.

## 0.15.0
- **History export and summary.** An **Export CSV** button under Print history downloads every recorded print (times in UTC,
  duration, grams, filament, energy and total cost). Two lines show the last 7 and 30 days: prints, hours, grams and cost.
  File names that a spreadsheet could run as a formula are made harmless with a leading apostrophe.

## 0.14.0
- **Maintenance reminders.** A Maintenance card lists jobs (extruder, nozzle, rails, belts) with how many print hours may pass
  between them. The app counts the time of every print that ends; a job turns due soon, then due; you mark it done. One alert
  (`maintenance_due`) when a job becomes due, plus the Home Assistant sensors `sensor.ad5x_print_hours` and
  `binary_sensor.ad5x_maintenance_due`. Jobs, intervals and the hour total are editable and saved in the data folder.

## 0.13.0
- **Estimated cost on the Job card.** While a print runs, a small line under Progress shows `Est. cost ~£2.89`, worked out from
  your spool prices (plus electricity if set up). It uses the slots you chose when you started the print from the panel, and
  the file's own slots otherwise. Nothing is shown if a colour cannot be priced or the file is not in the printer's list.

## 0.12.0
- **Print again.** Each row in the print history has a **Print again** button that opens the usual Start print dialog with
  the filament slots you used last time already chosen (if they still hold filament). The slot choice is now stored with each
  print started from the panel; older history entries have none and fall back to the file's own slots. If the file is no
  longer on the printer you are told to upload it again.

## 0.11.0
- **Delete files from the printer (experimental, off by default).** New option adds a **Delete** button to the Files list. No
  delete command is documented for the printer, so the app tries two forms and then checks the printer's own file list; it
  reports "deleted" only if the file is really gone. Idle printer only, confirmation required, read-only mode disables it.

## 0.10.4
- **Fewer blank pictures in the Files list.** Each picture used to make the app read the printer's whole file list again, so a
  page of ten files sent about thirty requests at once, and a busy printer refused some of them. Now the list the app already
  has is reused, pictures are remembered for ten minutes, at most two are fetched at a time, and a refused one is tried again
  once after a few seconds.

## 0.10.3
- **Estimated cost on each file** in the printer's file list ("10h 23m · 340.0 g · ~£6.80"). Each colour is priced from the
  spool in the slot the file was sliced for, otherwise from your other spools of the same material; if any colour cannot be
  priced, no figure is shown. Electricity is added when it is set up in the options.

## 0.10.2
- The **Currency symbol** now defaults to `£` (it was `$`). If you already installed an earlier version, the option keeps the
  value you had: change it under **Configuration** if prices still show `$`.

## 0.10.1
- The start and estimated end times are now small lines under **Elapsed** and **Remaining** ("Started 10:24",
  "Ends about 21:10") instead of two extra columns.

## 0.10.0
- **Cost per print.** Spools have a **Price paid**; each print is charged for the filament it used, fixed when the print
  ends. Shown on history rows, in the history summary, in the Send dialog and in the usage list. Optional electricity cost
  from the new options **Electricity price per kWh** and **Printer average power (W)**; new option **Currency symbol**.

## 0.9.0
- **Home Assistant sensors and events.** The printer is published as sensors (status, progress, file, layer, nozzle and bed
  temperature, elapsed and remaining time, estimated end, the four filament slots, online/printing/problem/spool-low flags)
  and every print alert is also fired as an event (`ad5x_monitor_finished` ...), so dashboards and automations work with no
  extra setup. One-way only: nothing can be controlled from Home Assistant. Turn off with the new option **Home Assistant
  sensors and events**. The add-on now asks for Home Assistant API access.

## 0.8.6
- The Job card now shows when the print **started** and when it is **estimated to end** (with the weekday or date when it is
  not today). The start is worked out from the elapsed time and kept for the whole job, so pausing does not move it.

## 0.8.5
- The **Save 3D view** button is greyed out while the drawing is still being built ("Building the 3D view…") and turns on
  when it is ready (or says it could not be built).

## 0.8.4
- **3D view for a print that is already running:** upload the same file that is printing and the review dialog offers
  **Save 3D view**. Nothing is sent to the printer; the drawing is saved so the Job card can show it.

## 0.8.3
- **Fixed: no 3D view for big prints.** Building the drawing of a large file takes longer than the 25 seconds Send used to
  wait, and the drawing was then silently dropped. Send now returns at once, the drawing is finished in the background and
  saved when ready, and the time allowed went from 60 s to 240 s. The log says how long it took.

## 0.8.2
- You can now upload (or pick a slicer file) and review it while a print is running; sending still waits until the printer is
  idle, and the review dialog says so.
- The log says, as soon as a file is uploaded, whether a 3D drawing could be built and how many layers it has.

## 0.8.1
- The log now says whether a 3D drawing was saved for a sent file (or why not), and the Job card says when a drawing exists
  but is not shown because its layer count differs from the printer's, instead of always blaming "not sent with Upload".

## 0.8.0
- **From your slicer:** sliced files saved into a shared folder (default `/share/orcaslicer`, mounted read-only) are
  listed in the Files card; **Send…** runs them through the usual review dialog (preview, slot mapping, spool check).
  Only plain files are offered (no links, sub-folders or hidden files) and the folder is never modified.
- Optional **Slicer web address** adds an **Open OrcaSlicer** link.

## 0.7.3
- **Rolling backups of the spool list.** A copy of the previous list is kept before it is overwritten (at most every
  10 minutes, and always before a delete, an import over the list, or a restore); the newest 10 are kept. If the spool
  file is damaged or missing, the newest good backup is restored automatically with a notice. **Backups…** on the
  Spools card restores one by hand (and the current list is backed up first, so it can be undone).

## 0.7.2
- **Fix: spools, print history, the saved chart and the 3D drawings were never actually saved when running as a Home
  Assistant add-on, and were lost on every restart or update.** The server runs as an unprivileged user for safety,
  but Home Assistant's `/data` folder belongs to root, so every save failed and the errors were hidden. The add-on now
  prepares its own folder (`/data/ffdash`) for that user before dropping privileges, and keeps its privileges if that
  is not possible. **Anything you added in an earlier version was only ever kept in memory and cannot be recovered;
  please add your spools again.**
- Saving problems are no longer silent: a red banner appears in the panel and an error is written to the log. The
  Spools card also says so when no data folder is configured.

## 0.7.1
- The material in the spool and slot dialogs is now a dropdown (PLA, PETG, PETG-CF, ABS, ASA, TPU, ... and
  **Other…**). The old text box only suggested values matching what was typed, so with "PLA" pre-filled PETG never appeared.
- Spools can have a **Bought at** link, shown on the spool and included in the `spool_low` alert. Only plain http(s)
  links are accepted.

## 0.7.0
- **Built-in spool tracking**, so no separate Spoolman service is needed: record your spools, say which one is in
  which slot, and the grams each print used are taken off automatically (estimates from the slicer's per-color grams,
  or the printer's own estimate). The Filament card shows each slot's remaining grams.
- The send and start dialogs warn when a spool has less filament than the file needs.
- New `spool_low` alert and a **Low spool alert** option (default 50 g, 0 = off).
- Export and import the spool list as JSON.

## 0.6.0
- **More print alerts** (same webhook): `cooled` (bed below a temperature after a print ended: "safe to remove"),
  `runout` (the filament slot feeding the print is empty), `stalled` (no progress for a set time while printing),
  and `offline` / `reconnected` (the printer was unreachable for 2 minutes during a print).
- New options **Bed cooled alert** (default 40 °C) and **Stalled print alert** (default 20 minutes).

## 0.5.1
- Fix: the **3D / Top / Model** buttons were shown for every print, even ones with no drawing (where they did
  nothing), and an empty preview box with buttons was shown while the printer was idle. A CSS rule was overriding
  the page's "hidden" setting. The buttons now only appear when a drawing exists.
- A short hint explains that the 3D view is available for files sent with Upload.
- The thumbnail's dimming is lighter, with a line marking the current layer.

## 0.5.0
- **See what is printed without a camera.** The job card can show a 3D or top-down drawing of the toolpath so far
  (finished layers in your filament colors, the rest as a faint outline) for files sent through Upload, or the
  model thumbnail dimmed above the current layer so it fills up as the print grows.
- The upload dialog shows the sliced 3MF's preview picture before you send.

## 0.4.0
- **Print history:** finished, cancelled and failed prints are listed with duration and estimated filament, and kept
  across restarts. The temperature chart is also restored after a restart.
- **Preheat presets** (PLA, PETG, ABS, TPU) and a **Cool down** button, for an idle printer.
- **Part fan and chamber fan** sliders while printing. Changing a fan keeps the Z offset, speed and other fan.
- Print alerts now include the estimated filament used for finished, cancelled and failed prints.

## 0.3.1
- **Fix: changing the print speed no longer resets the Z offset and fan speeds.** The printer's live-tuning
  command always carries Z offset, speed and both fans together, and the library filled the ones we did not
  mention with defaults (Z offset 0, fans 100%), so moving the speed slider during a print reset your Z offset
  and fans. The current values of everything else are now sent along. If you used the speed slider on an
  earlier version, check the Z offset and fan speeds on your printer.
- The speed slider is disabled, and the server refuses it, when no print is running (the printer rejects it then).

## 0.3.0
- **Print alerts:** optional "Alert webhook ID" posts started / paused / resumed / finished / cancelled / failed to
  a Home Assistant automation. No access to Home Assistant's API is needed.
- **Filament slots:** click a slot to change its material and color label.
- **Upload and print:** upload a sliced 3MF or G-code from the panel, review it (time, weight, warnings), map each
  color to a loaded slot and send it, optionally starting the print.

## 0.2.5
- Z offset is shown rounded (0.06 mm, not 0.05999999865889549 mm).
- The AD5X has no heated chamber, so the chamber reading and chart entry are hidden for it.
- The filament line now reads "Used so far (est.)" with the weight only: the printer's estimates are scaled by
  print progress, and the length figure did not match the weight.

## 0.2.4
- Fix the sidebar panel showing a blank grey page. Home Assistant displays the add-on inside a frame, and the
  page's security policy forbade all framing. It now allows framing by Home Assistant's own origin only.

## 0.2.3
- The log now says when the add-on connects to the printer (`Connected to the printer: AD5X 'name' (firmware ...)`),
  when the connection is lost, and when it comes back. Repeated failures are logged once, with an occasional
  reminder, instead of on every attempt.

## 0.2.2
- Add an icon and logo for the add-on store.

## 0.2.1
- With a printer IP set and no serial number, the serial is now read over the printer's TCP control port
  (8899), which works from the add-on container. Previously this relied on UDP discovery, which some printers
  do not answer when addressed directly.
- A clearer message (and a hint to enter the serial number) when the serial cannot be read.
- A stray trailing full stop in "Network to scan" is ignored, and invalid values now show an example.

## 0.2.0
- The printer is now found automatically: the IP address and serial number are optional. Set "Network to scan"
  (for example 192.168.1.0/24) because broadcast discovery cannot leave the add-on container.
- If a serial number is set, only a printer reporting that serial is accepted.
- The add-on follows the printer if its IP address changes.

## 0.1.0
- First release: monitoring panel and printer controls through Home Assistant ingress.
