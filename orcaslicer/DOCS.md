# OrcaSlicer

[OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer) running in your browser, so you can slice without leaving your
Home Assistant setup. It saves sliced files where the **AD5X Monitor** add-on can pick them up and send them to your printer.

This add-on is a thin wrapper around the published OrcaSlicer container image from linuxserver.io; nothing from it is copied
into this repository. It is **experimental**: see *First start* below.

## Set up
1. Install the add-on and open **Configuration**. Set a **Password** (8-64 characters: letters, digits and `. _ @ # % + = -`).
   The add-on will not start without one, because the slicer's web page would otherwise be open to everyone on your network.
2. Start it. The first start downloads and builds the image (about 1.5 GB), which can take several minutes.
3. Click **Open Web UI** (or open `https://<your Home Assistant address>:3001`). Your browser will warn about the certificate,
   because it is self-signed; accept it. Log in with your username and password.

## Use it with AD5X Monitor
1. Slice as usual in OrcaSlicer.
2. Export the sliced file (**Export plate sliced file** for a `.3mf`, or **Export G-code**) and save it in the **exports**
   folder (it is in OrcaSlicer's home folder, so it is where the save dialog starts).
3. Open **AD5X Monitor**. The file appears under **From your slicer** in the Files card. **Send…** opens the review dialog
   (preview, colors mapped to your slots, spool check) and nothing reaches the printer until you confirm.
4. In the AD5X Monitor options you can set **Slicer web address** to this add-on's address to get an **Open OrcaSlicer** link.

**Test with a tiny print first.** This is upstream OrcaSlicer. Flashforge also publishes its own version of the slicer for the
AD5X, and I could not check whether upstream OrcaSlicer produces files the AD5X accepts (especially multi-color jobs).
Start with a small single-color `.gcode`.

## First start (read this)
This add-on was written without being able to run the container, so the first start is the real test.
- **No password set:** the log says so and the add-on stops. Set one.
- **Blank or crashing window:** the image recommends 1 GB of shared memory, and Docker's default is 64 MB. Home Assistant
  does not let an add-on change this, so a blank screen or crashes while loading a model may be down to it. Tell the
  maintainer what you see and what the log says.
- **Slow:** slicing uses a lot of processor time, and about 2 GB of memory is a sensible minimum.
- **Not in the sidebar:** streaming-desktop add-ons are known to misbehave inside Home Assistant's sidebar (connections get
  dropped), so this add-on is opened through its own port and the **Open Web UI** button instead. To get a shortcut in a
  dashboard, add a **Webpage** card with the same address (your browser may refuse to show an `https` page with a
  self-signed certificate inside another page; the button always works).
- **Only amd64** is declared, because the image's other architectures were not verified.

## Security
- The slicer's page is protected by the username and password above, over HTTPS with a self-signed certificate. Use it on
  your home network only; **do not forward port 3001 to the internet**.
- Anyone who can log in can use the slicer and see the files it can reach: its own settings and the shared export folder.
- The shared folder `/share/orcaslicer` is created with mode `1777` (like `/tmp`): every add-on can read it, but only a
  file's owner can remove or rename it. AD5X Monitor mounts it read-only.

## Where things are
- **Settings and profiles:** the add-on's configuration folder, which is part of Home Assistant backups.
- **Exported files:** `/share/orcaslicer`. Re-slice if they are lost; they are not part of an add-on backup.
- Uninstalling the add-on removes its settings.

## Licence and credits
OrcaSlicer is open source (I believe AGPL-3.0; check the project). This add-on only builds on the container image published
by linuxserver.io and is not affiliated with either project.
