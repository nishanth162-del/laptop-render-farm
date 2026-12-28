# Laptop Render Farm

Renders one Blender animation on several of your own laptops at once, and only while nobody is using them.

One computer is the **manager**. It has a web page where you add a `.blend` file. Every laptop runs a small **laptop app** that waits until the laptop is free, renders one frame at a time, and sends it back. When all frames are in, the manager joins them into an MP4.

- A laptop starts helping after 5 minutes without mouse or keyboard. The moment you touch it, Blender closes and the frame goes to another laptop.
- It does not start on battery, during a full-screen film or game, or while your own programs keep the laptop busy.
- Work is shared by what each laptop can do. Each one is timed on a small standard scene, so a laptop that is three times as fast gets about three times the frames. Near the end, a slow laptop gets no frame that the others would finish sooner.
- Scenes that need more graphics memory than a laptop has go to laptops that have enough.
- If a laptop sleeps, loses Wi-Fi or is switched off, its frame goes to another one after about 25 seconds.

It is made for **Blender** (Cycles and EEVEE). Unreal Engine is an [optional extra](#unreal-engine-optional).

## Set it up (Windows)

You need [Blender](https://www.blender.org/download/) on every laptop, **the same version everywhere** (for example 5.0 on all). Use the installer from blender.org, not the Microsoft Store. Nothing else has to be installed when all laptops are on the same Wi-Fi or cable network.

**Are they on different internet connections?** Follow [Laptops in different places](#laptops-in-different-places) instead of the steps here.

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

The laptop appears on the web page. The first time it is free, it measures its speed for up to a minute. The manager's own laptop can render as well: do the same there.

To have the app start by itself after signing in to Windows, double-click **Start-With-Windows** once. Run it again to undo.

### 3. Your first render

1. In Blender choose **File > External Data > Pack Resources** and save, so the textures travel inside the file. Bake any simulations first.
2. Add the `.blend` on the web page and press **Quick preview first**. You get 8 small frames from across the video within minutes, and an estimate for the full render. Press **Looks right, render it all** when you are happy with them.
3. For a quick test, choose **Render: Always** for a laptop, so you do not have to wait 5 minutes.

Frames and videos are in the `LaptopRenderFarm` folder in your user folder on the manager, and can be downloaded from the web page.

## Laptops in different places

For example, one laptop holds the project and another one, on its own internet connection, does all the rendering. A private network app connects them. It gives each laptop a fixed address that only your own laptops can reach, and encrypts everything between them. You do not have to change anything in a router, and it works on a phone hotspot too.

Choose one, the same for both laptops:

- **[Tailscale](https://tailscale.com/download)** is the simplest. Its free plan is [for non-commercial use](https://tailscale.com/pricing?plan=personal).
- **[NetBird](https://docs.netbird.io/get-started/install)** is [free for up to 5 people](https://netbird.io/pricing), also for small teams. On its website, turn off **Settings > Authentication > Peer Session Expiration**, or it asks you to sign in again [every 24 hours](https://docs.netbird.io/manage/settings/enforce-periodic-user-authentication).

### On both laptops

1. Install the app you chose, and sign in with the **same account** on both.
2. Install the same version of Blender from blender.org.

### On the laptop with the project

1. On this GitHub page press **Code > Download ZIP**, then right-click the zip and choose **Extract All**.
2. Double-click **Start-Manager**. When the Windows firewall asks, allow **Private networks**.
3. Look at the line **From anywhere else** in its window. It shows an address that starts with `http://100.` and, further down, a password. If it says that the app is not connected, open the app and sign in.

Do not run Start-Laptop here if the other laptop should do all the rendering. Keep this laptop on and connected while it renders.

### On the laptop that renders

1. Open that `http://100.` address in a browser and sign in with the password.
2. Press **Add a laptop > Download the laptop app**, and extract the zip.
3. Double-click **Start-Laptop** and leave its window open.

Then, on the web page, set that laptop to **Render: Always**, so it does not wait until nobody uses it. Add your `.blend` and press **Quick preview first**. If a Python script makes your scene, run it in Blender first and save the result as a `.blend`.

### When the connection is slow or drops

- Large projects and frames travel in small pieces. After a break the copy goes on where it was, also after a restart.
- The rendering laptop gets work for up to an hour ahead, so it goes on without a connection. Finished frames wait on its disk until they have arrived, even if it is switched off in between.
- A laptop that stays away for more than two and a half minutes gets a mark on the web page, and its frames may go to another laptop.
- The project is copied once. After that, only finished frames are sent. A Full HD frame is often 2 to 5 MB.

The same setup works at home: laptops use the home network when they find each other there, and the private network otherwise.

## What else it can do

- **Sound.** Choose a voiceover or music with the project, or add it later with **Add sound**, and it is put under the MP4. Sound that is already in Blender's video sequencer is included by itself.
- **Send from Blender.** Under **Send from Blender** on the web page, download the add-on and install the zip in Blender (**Edit > Preferences > Add-ons > Install from Disk**). A **Render farm** box appears in the Render properties. It packs a copy of the open scene, textures included, and sends it. Your own file is not changed.
- **Phone alerts.** Turn them on at the bottom of the web page and follow the three steps there. They use the free app [ntfy](https://ntfy.sh), which needs no account. You hear when a render or preview is finished, when a laptop drops out or gets too hot, and when a render is stuck.
- **Urgent.** An urgent render goes ahead of the others. Frames that are already being rendered are finished first.
- **Time left.** Each render shows when it will be done, counting the laptops that are free right now and the renders before it.
- **Heat.** A laptop pauses in the middle of a frame when its graphics card reaches 87 °C (the processor: 97 °C) and carries on where it was once it has cooled 12 degrees. You can change the limit for each laptop.
- **Wrong frames.** A picture that is completely black, or that looks nothing like the frames before and after it, is rendered once more, on another laptop if possible. If the second try looks the same, it was meant to be so and is kept.
- **Scene check.** Before a render starts, the farm looks for missing textures, simulations that are not baked, a missing camera, and a project from a newer Blender. It also says which laptops cannot help, and why.

## On macOS or Linux

Install Blender and Python 3.10 or newer, then use `./start-manager.sh` and `./start-laptop.sh`. The two systems can be mixed with Windows. On Linux, noticing that a laptop is free works on the GNOME desktop, or elsewhere with `xprintidle` installed.

## Good to know

- **Graphics cards.** Cycles uses NVIDIA, AMD, Intel Arc or Apple cards when Blender supports them, and the processor otherwise. Most integrated graphics are not supported by Cycles, so those laptops use the processor.
- **EEVEE on laptops with two graphics chips.** In Windows, open **Settings > System > Display > Graphics**, add `blender.exe` and choose **High performance**. Otherwise EEVEE may run on the slower chip.
- **Sleep.** While there is work, the app keeps a plugged-in laptop awake. Closing the lid still puts it to sleep unless you change that in Windows.
- **Warnings.** The manager checks each project first. It holds the job if files are missing from it or a simulation is not baked.
- **Python scripts in a project** do not run, because a `.blend` from somewhere else could contain harmful ones. If your own rig needs them, tick the box when adding the project. The box only shows on the manager's own computer.
- **Temperatures.** The farm reads NVIDIA graphics cards, and the processor where Windows tells its temperature. Many laptops do not. If a laptop's line on the web page shows no °C, the farm cannot protect it from heat.
- **Graphics memory.** The need of a scene is measured while Cycles renders it. EEVEE does not report it, so there the farm goes by a guess and by which laptops run out.
- **One file per frame.** The farm saves what the camera renders as PNG. Extra files from File Output nodes stay on the laptop that made them.
- **Updating.** Close the manager, replace its folder with the new one from GitHub, and start it again. The other laptops notice and update themselves between two frames. If a new version does not start on a laptop, it goes back to the one before. Laptops from before 25 December 2026 need the download from **Add a laptop** once more. The Blender add-on does not update itself.

## Unreal Engine (optional)

You can ignore this if you use Blender. Nothing about Unreal shows on the web page until a laptop with Unreal has joined.

- Every laptop that should help needs the same Unreal version as the project, installed with the Epic Games Launcher. The manager needs Blender, which joins the frames.
- Zip the whole project folder, but leave out `Saved`, `Intermediate` and `DerivedDataCache`. Add the zip on the web page, open **This is an Unreal Engine project**, and fill in the map, the level sequence, and the first and last frame.
- Each laptop renders a run of about ten minutes of frames at a time with Movie Render Queue and its standard settings.
- **This part has not been tried with a real Unreal installation yet.** It was tested against a stand-in. Start with a few frames of a small project.

## Safety

This is made for your home network and a private network app. Do not open its port to the internet. The manager answers only your home network and the app's own addresses.

- A laptop can only join with the join code inside its download. Laptops and manager sign everything they send each other with it, so neither can be impersonated, and changed files are refused.
- The web page needs the password. Ten wrong tries lock it for five minutes.
- Laptops only take a new version of the app from the manager they joined. The manager signs it with a private key that never leaves it, so the join code alone is not enough to send them one.
- Phone alerts pass through ntfy's public server and hold the names of your renders and laptops. They are off until you turn them on.
- Tailscale and NetBird encrypt the traffic. On the same Wi-Fi without them it is not encrypted. Someone who is already on your Wi-Fi and knows how to listen could see your project, and the join code while the laptop app is being downloaded.
- To change the password and join code, close the manager, delete `config.json` in the `LaptopRenderFarm` folder, and start it again. Every laptop then needs a new download, and Blender the new add-on.

## If something is wrong

| What you see | What to do |
| --- | --- |
| A laptop cannot open the web page | First try **Fix-Firewall** in the manager's folder: double-click it, allow the change, and start the manager again. In different places: is Tailscale or NetBird connected on both laptops, with the same account? On the same Wi-Fi: on the manager, search Windows for **Allow an app through Windows Firewall** and tick **Private** for `python.exe`. Also check that your Wi-Fi is not set to Public: **Settings > Network & internet > Wi-Fi > (your network) > Private network**. Some guest Wi-Fi networks keep devices apart. |
| "This job needs Blender 5.0 and no connected laptop has it" | Install that version. Several versions can be installed side by side. |
| "Every connected laptop failed" | The reason is shown under the job. Update the graphics driver if it mentions the driver, then press **Try again**. |
| "This scene is too big for every connected laptop" | Tick **Processor only** for a laptop with plenty of normal memory, or make the textures smaller. |
| No phone alert arrives | Press **Send a test**. Check that the topic in the ntfy app is exactly the one on the web page. |
| A laptop never becomes free | Its line on the web page says why. A game controller or a shaky mouse can count as somebody using it. |

## For developers

Python standard library only. `farm/jobs.py` decides who renders what, `farm/manager.py` is the web server, `farm/worker.py` the laptop app, `farm/client.py` and `farm/outbox.py` move files over bad connections, `blender_scripts/` runs inside Blender, and `blender_addon/` is the button. Files that laptops need must be listed in `farm/update.py`.

```
python -m unittest tests.test_rules      # seconds, no Blender needed
python -m unittest tests.test_render     # a whole farm on one computer, with real Blender
```

The **Windows test** workflow runs both on Windows. Start it by hand from the Actions tab.
