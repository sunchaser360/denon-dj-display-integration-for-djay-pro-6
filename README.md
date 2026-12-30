# Denon DJ Display Integration for djay Pro 6
**Author:** jenztag

<img width="1380" height="874" alt="image" src="https://github.com/user-attachments/assets/98178303-b923-4019-a7d4-7dd90384eb63" />


This program shows your djay decks live on the touchscreen of your Denon DJ device: waveforms, beatgrid, cue points, sections, BPM, key and remaining time.

It is a private hobby project. It does not come from Denon DJ, inMusic or Algoriddim, and they do not support it. Use it at your own risk. Try it at home before you play out with it.

## What you need

- a **Denon DJ device** with a touchscreen and Computer Mode, see Supported devices. Without the device, the screen opens in your browser.
- a **Mac**; developed and used on a model with an Apple chip
- **djay Pro 6**, the first version with OSC
- a USB cable from the computer port of the device to the Mac
- an internet connection for the first start

## Supported devices

**Tested:** SC LIVE 4.

**Untested:** The program also tries every other Denon DJ device that offers its screen over USB in Computer Mode. It has not been tried on any of them yet. It assumes a resolution of 1280 x 800. If two devices are connected, it uses the first one whose screen is free.

If it works on your device, or if it does not, please report the model and the lines the program prints at the start.

## One-time setup

### 1. Prepare djay

1. Open **djay Pro > Settings > Advanced**.
2. Turn on **Enable OSC**.
3. Enter the address `127.0.0.1` and the port `10000`.

### 2. Switch the device to Computer Mode

1. Connect the device to the Mac by USB.
2. Swipe down from the top of the touchscreen and tap **SOURCE**.
3. Tap the computer icon and confirm with **YES**.

These steps are for the SC LIVE 4. They can differ on other models.

### 3. Start the program for the first time

1. Unzip the file and put the folder where you want to keep it.
2. Open the **Terminal** app.
3. Type `bash` and a space. Then drag the file `Start.command` into the Terminal window and press Return.

On first use the program downloads its components. If macOS offers to install the developer tools, confirm it and start again afterwards.

You can also double-click `Start.command`. If macOS blocks the file, allow it under **System Settings > Privacy & Security** with **Open Anyway**.

## How to use it

1. Quit VirtualDJ, Serato and Engine DJ. Only one program can use the screen.
2. Run `Start.command`.
3. **Load your tracks in djay only after that.** djay sends the title only when a track loads.
4. Tap a scrolling waveform to change the zoom (4, 8, 16 or 32 seconds).
5. Quit the program in the Terminal with **Ctrl + C**.

## Without a device: screen in the browser

If no Denon DJ screen in Computer Mode is found, the program opens the screen in your browser. It shows the same picture as the device.

- **Clicking** replaces tapping the touchscreen.
- Press **F** to turn full screen on or off.
- With `--window` the screen opens in the browser even when a device is connected.
- To switch to the device, connect it and restart the program.

The page can only be reached from your own Mac.

## What you see

| Element | Meaning |
|---|---|
| Red markers with a number | start of a bar and bar number |
| Moving bar between the decks | beat offset while both decks play: center = in sync, left = the lower deck is behind, right = it is ahead; green means under 10 ms |
| Four small boxes at the top | current beat in the bar |
| Colored flags | cue points with number and name |
| Band with Intro, Drop and so on | sections: strong color = reported by djay, pale = estimated |
| "> Drop in ~8 bars" | next section; "~" means estimated |
| Colored box such as 8A | key in Camelot notation |

## Files and streaming

**Music files on your Mac:** The colored waveform and the estimated sections appear shortly after loading.

**Streaming (Beatport, for example):** There is no file, so waveform and sections build up while the track plays. The program remembers them, and they are there right away the next time you load the track. To prepare a track, let it run once with the fader closed.

**Tip for exact sections:** Click through them once in djay's overview waveform from left to right, pausing about half a second each time.

## If something does not work

| Problem | Solution |
|---|---|
| Screen opens in the browser instead of on the device | turn on Computer Mode, check the USB cable, restart the program |
| "The screen of ... is in use" | quit VirtualDJ, Serato and Engine DJ |
| "UDP port 10000 is in use" | another OSC program is running; quit it |
| "No OSC signal from djay" | turn on OSC in djay, check address and port |
| "Unknown title" | reload the track in djay |
| No waveform although the file exists | allow access to the music folder or name the folder with `--music` |
| Picture stutters | start with `--fps 12` |
| Waveform does not match the beatgrid | shift it with `--offset 15` (milliseconds, may be negative) |
| Screen freezes | restart the device |
| "... offers no screen" | turn on Computer Mode; if it is on, the model does not offer its screen this way |
| Device is found but the screen stays dark or is cut off | try a different resolution, for example `--size 1024x600` |

## Options

Add options after `Start.command` in the Terminal, for example:

```
bash Start.command --music "/Volumes/Drive/Music" --height 70
```

| Option | Effect | Default |
|---|---|---|
| `--music FOLDER` | additional music folder | none |
| `--height PERCENT` | height of the scrolling waveform | 60 |
| `--fps NUMBER` | frames per second | 20 |
| `--offset MS` | shift the waveform by hand | 0 |
| `--no-align` | do not align the waveform to the beatgrid | off |
| `--window` | always show the screen in the browser | off |
| `--port NUMBER` | different OSC port | 10000 |
| `--size WxH` | screen resolution of the device | 1280x800 |

## What happens on your Mac

- The program reads djay's library to find file paths and cue points. It changes nothing there.
- It sends no data to the internet. Only the setup downloads components.
- It creates two folders.

To remove it, delete the program folder and these two folders in Finder (**Go > Go to Folder**):

- `~/Library/Caches/denon-djay-display`
- `~/Library/Application Support/denon-djay-display`

## Sharing

Always share the complete ZIP file, including `NOTICES.txt`. The program contains a part ported from another project whose license requires this notice.
