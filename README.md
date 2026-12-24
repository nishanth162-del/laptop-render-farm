# Laptop Render Farm

Renders one Blender animation on several of your own laptops at once, and only while nobody is using them.

One computer is the **manager**. It has a web page where you add a `.blend` file. Every laptop runs a small **laptop app** that waits until the laptop is free, renders one frame at a time, and sends it back. When all frames are in, the manager joins them into an MP4.

- A laptop starts helping after 5 minutes without mouse or keyboard. The moment you touch it, Blender closes and the frame goes to another laptop.
- It does not start on battery, during a full-screen film or game, or while your own programs keep the laptop busy.
- Fast laptops simply take more frames. If a slow or frozen laptop still holds one of the last frames, a faster one renders it too and the first result counts.
- If a laptop sleeps, loses Wi-Fi or is switched off, its frame goes to another one after about 25 seconds.

It works with **Blender only** (Cycles and EEVEE). It does not render Unreal Engine projects.

## Set it up (Windows)

You need [Blender](https://www.blender.org/download/) on every laptop, **the same version everywhere** (for example 5.0 on all). Use the installer from blender.org, not the Microsoft Store. Nothing else has to be installed. All laptops must be on the same Wi-Fi or cable network.

### 1. The manager

Pick the laptop that can stay on and plugged in. One without a graphics card is a good choice, since managing is light work.

1. On this GitHub page press **Code > Download ZIP**, then right-click the zip and choose **Extract All**.
2. Double-click **Start-Manager**. If Windows warns about an unknown file, choose **More info > Run anyway**, or **Run**.
3. When the Windows firewall asks, allow **Private networks**.

The web page opens by itself. The window also shows an address for the other laptops, like `http://192.168.1.20:8470`, and a password. Leave the window open.

### 2. Each laptop that should render

1. On that laptop, open the address from the manager's window in a browser and sign in with the password.
2. Press **Add a laptop > Download the laptop app**, then extract the zip.
3. Double-click **Start-Laptop** in the extracted folder.

The laptop appears on the web page. The manager's own laptop can render as well: do the same there.

To have the app start by itself after signing in to Windows, double-click **Start-With-Windows** once. Run it again to undo.

### 3. Your first render

1. In Blender choose **File > External Data > Pack Resources** and save, so the textures travel inside the file. Bake any simulations first.
2. Add the `.blend` on the web page. Try frames 1 to 24 first.
3. For a quick test, choose **Render: Always** for a laptop, so you do not have to wait 5 minutes.

Frames and videos are in the `LaptopRenderFarm` folder in your user folder on the manager, and can be downloaded from the web page.

## On macOS or Linux

Install Blender and Python 3.10 or newer, then use `./start-manager.sh` and `./start-laptop.sh`. The two systems can be mixed with Windows. On Linux, noticing that a laptop is free works on the GNOME desktop, or elsewhere with `xprintidle` installed.

## Good to know

- **Graphics cards.** Cycles uses NVIDIA, AMD, Intel Arc or Apple cards when Blender supports them, and the processor otherwise. Most integrated graphics are not supported by Cycles, so those laptops use the processor.
- **EEVEE on laptops with two graphics chips.** In Windows, open **Settings > System > Display > Graphics**, add `blender.exe` and choose **High performance**. Otherwise EEVEE may run on the slower chip.
- **Sleep.** While there is work, the app keeps a plugged-in laptop awake. Closing the lid still puts it to sleep unless you change that in Windows.
- **Warnings.** The manager checks each project first. It holds the job if files are missing from it or a simulation is not baked.
- **Python scripts in a project** do not run, because a `.blend` from somewhere else could contain harmful ones. If your own rig needs them, tick the box when adding the project. The box only shows on the manager's own computer.
- **Sound.** The joined video is silent. Add sound in your video editor.
- **One file per frame.** The farm saves what the camera renders as PNG. Extra files from File Output nodes stay on the laptop that made them.
- **Updating.** Replace the manager's folder, then download the laptop app again on each laptop.

## Safety

This is made for a home network. Do not open its port to the internet.

- A laptop can only join with the join code inside its download. Laptops and manager sign everything they send each other with it, so neither can be impersonated, and changed files are refused.
- The web page needs the password. Ten wrong tries lock it for five minutes.
- The traffic itself is not encrypted. Someone who is already on your Wi-Fi and knows how to listen could see your project, and the join code while the laptop app is being downloaded.
- To change the password and join code, close the manager, delete `config.json` in the `LaptopRenderFarm` folder, and start it again. Every laptop then needs a new download.

## If something is wrong

| What you see | What to do |
| --- | --- |
| A laptop cannot open the web page | Is it on the same network? On the manager, search Windows for **Allow an app through Windows Firewall** and tick **Private** for `python.exe`. Also check that your Wi-Fi is not set to Public: **Settings > Network & internet > Wi-Fi > (your network) > Private network**. Some guest Wi-Fi networks keep devices apart. |
| "This job needs Blender 5.0 and no connected laptop has it" | Install that version. Several versions can be installed side by side. |
| "Every connected laptop failed" | The reason is shown under the job. "Out of memory" means that the scene is too big for that graphics card: tick **Processor only** for that laptop, or make the textures smaller. |
| A laptop never becomes free | Its line on the web page says why. A game controller or a shaky mouse can count as somebody using it. |

## For developers

Python standard library only. `farm/jobs.py` decides who renders what, `farm/manager.py` is the web server, `farm/worker.py` the laptop app, and `blender_scripts/` runs inside Blender.

```
python -m unittest tests.test_rules      # seconds, no Blender needed
python -m unittest tests.test_render     # a whole farm on one computer, with real Blender
```

The **Windows test** workflow runs both on Windows. Start it by hand from the Actions tab.
