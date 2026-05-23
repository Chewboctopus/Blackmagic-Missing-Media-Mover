# DaVinci Resolve Move & Relink Toolkit

A powerful, native Python script for DaVinci Resolve Studio that safely moves, consolidates, and reorganizes your media pool files without breaking links.

This tool acts like DaVinci Resolve's built-in Media Management window, but provides much more flexibility: allowing you to move media from wherever it is currently located into a single designated archive directory, while automatically maintaining all bin structures and relinking the timeline.

## Features
- **Smart Directory Reorganization:** Choose to flatten all your files into a single folder, preserve their original scattered directory structures, or perfectly mirror your DaVinci Resolve Media Pool Bins as physical folders on your drive.
- **Three Safe Operation Modes:**
  - **Copy Only (No Deletion):** Perfect for shared storage. Copies all media to the target drive and relinks the current project, but leaves the original files completely untouched so other projects aren't broken.
  - **Safe Move (2-Step):** Copies all media to the target drive, relinks them in Resolve, and then waits for your manual confirmation before offering a one-click "Clean Up Originals" button to delete the old files.
  - **Direct Move (Low Storage):** If you are moving files across the same drive, it instantly renames/moves them. If moving to a new drive, it deletes the source files immediately as it goes to save space.
- **Image Sequence Support:** Automatically detects and safely moves frame-based image sequences (e.g. `[1000-2000].exr`) without treating them as thousands of individual clips.
- **Collision Resolution:** Automatically detects if two files have the same name and intelligently renames them (e.g., `clip_1.mp4`) so no media is ever overwritten.
- **Archive Protection Shield:** Whenever you successfully consolidate a project, the script secretly tags the target folder as an "archive". If you later run the script on a different project that happens to link to media inside that archive, the script will automatically detect the shield and *force* "Copy Only" behavior—blocking those files from ever being deleted and protecting your other projects.
- **Strict Safety Checks:** Automatically skips processing for any media files that are already located inside the target archive folder. This allows you to safely run the script over and over to continuously "sweep" stray files into your archive.
- **Log Export:** Built-in logging allows you to save a `.txt` receipt of exactly what files were moved and where.

## Installation
1. Locate your DaVinci Resolve Scripts folder:
   - **Mac:** `~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility/`
   - **Windows:** `%appdata%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility\`
2. Place `move_media_and_relink.py` inside the `Utility` folder.
3. Restart DaVinci Resolve.

## Usage
1. Open DaVinci Resolve Studio and load your project.
2. Navigate to the top menu bar: **Workspace > Scripts > move_media_and_relink**.
3. Select your **Scan Scope** (Entire Project, Selected Bins, or Active Timeline).
4. Browse for your **Destination Folder**. (By default, the script will automatically append the current Project Name to your chosen folder path).
5. Choose your **Operation Mode** and **File Structure**.
6. Click **Scan Project**. This will cache the files and show you exactly how much disk space is required.
7. Click **Start Process**!

## Requirements
- DaVinci Resolve Studio (The free version of Resolve does not support external Python scripting or UI generation).
- Python 3.6+ installed and linked to DaVinci Resolve (in Resolve Preferences > System > General).
