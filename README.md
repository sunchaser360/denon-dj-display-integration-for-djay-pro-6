# djay Pro 6 on the SC LIVE 4 screen

<img width="816" height="504" alt="image" src="https://github.com/user-attachments/assets/bac4f4ba-8b9f-4049-99ac-78a6b843d539" />


**Author:** jenztag

This program shows your djay decks live on the touchscreen of the Denon DJ SC LIVE 4: waveforms, beatgrid, cue points, sections, BPM, key and remaining time.

It is a private hobby project. It does not come from Denon DJ, inMusic or Algoriddim, and they do not support it. Use it at your own risk. Try it at home before you play out with it.

## What you need

- a Denon DJ **SC LIVE 4** (LIVE 2 should also work). Without the device, the screen opens in your browser.
- a **Mac**; developed and used on a model with an Apple chip
- **djay Pro 6**, the first version with OSC
- a USB cable from the USB-B port of the SC LIVE 4 to the Mac
- an internet connection for the first start

## One-time setup

### 1. Prepare djay

1. Open **djay Pro > Settings > Advanced**.
2. Turn on **Enable OSC**.
3. Enter the address `127.0.0.1` and the port `10000`.

### 2. Switch the SC LIVE 4 to Computer Mode

1. Connect the device to the Mac by USB.
2. Swipe down from the top of the touchscreen and tap **SOURCE**.
3. Tap the computer icon and confirm with **YES**.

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

## Without an SC LIVE 4: screen in the browser

If no SC LIVE 4 in Computer Mode is connected, the program opens the screen in your browser. It shows the same picture as the device.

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
| "The screen is in use" | quit VirtualDJ, Serato and Engine DJ |
| "UDP port 10000 is in use" | another OSC program is running; quit it |
| "No OSC signal from djay" | turn on OSC in djay, check address and port |
| "Unknown title" | reload the track in djay |
| No waveform although the file exists | allow access to the music folder or name the folder with `--music` |
| Picture stutters | start with `--fps 12` |
| Waveform does not match the beatgrid | shift it with `--offset 15` (milliseconds, may be negative) |
| Screen freezes | restart the SC LIVE 4 |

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

## What happens on your Mac

- The program reads djay's library to find file paths and cue points. It changes nothing there.
- It sends no data to the internet. Only the setup downloads components.
- It creates two folders.

To remove it, delete the program folder and these two folders in Finder (**Go > Go to Folder**):

- `~/Library/Caches/sclive4-djay`
- `~/Library/Application Support/sclive4-djay`

## Sharing

Always share the complete ZIP file, including `NOTICES.txt`. The program contains a part ported from another project whose license requires this notice.
