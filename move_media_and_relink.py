#!/usr/bin/env python3
import sys
import os
import re
import shutil
import threading
import time
import math
import traceback

# Attempt to resolve DaVinci Resolve scripting connection
try:
    resolve = globals().get('resolve')
    fusion = globals().get('fusion')
    bmd = globals().get('bmd')
except NameError:
    resolve = None
    fusion = None
    bmd = None

if not resolve or not fusion or not bmd:
    try:
        import DaVinciResolveScript as bmd
        resolve = bmd.scriptapp("Resolve")
        fusion = resolve.Fusion()
    except ImportError:
        # Default macOS installation path for scripting modules
        expected_path = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules/"
        if expected_path not in sys.path:
            sys.path.append(expected_path)
        try:
            import DaVinciResolveScript as bmd
            resolve = bmd.scriptapp("Resolve")
            fusion = resolve.Fusion()
        except ImportError:
            print("ERROR: Could not connect to DaVinci Resolve API. Ensure Resolve Studio is running.")
            sys.exit(1)

# Ensure UIManager is available (Studio version check)
try:
    ui = fusion.UIManager
    dispatcher = bmd.UIDispatcher(ui)
except AttributeError:
    print("ERROR: UIManager is only available in DaVinci Resolve Studio.")
    sys.exit(1)

class ResolveMediaToolkit:
    def __init__(self):
        self.clips_data = []  # List of dicts holding scanned clip info
        self.clip_uid_to_bin_path = {}  # Cache of UID -> bin hierarchy list
        self.clip_tree_items = {}  # Cache of UID -> TreeItem UI widget
        self.relinked_files = {}  # Map of src_file -> dst_file for cleanup
        self.logs_list = []
        self.is_running = False
        self.is_cancelled = False
        
        # UI Widgets
        self.win = None
        self.scope_combo = None
        self.op_combo = None
        self.struct_combo = None
        self.dest_edit = None
        self.scan_btn = None
        self.start_btn = None
        self.clean_btn = None
        self.dry_run_check = None
        self.summary_label = None
        self.media_tree = None
        self.progress_bar = None
        self.log_edit = None

    def log_message(self, msg, level="INFO"):
        timestamp = time.strftime("%H:%M:%S")
        log_line = f"[{timestamp}] [{level}] {msg}"
        print(log_line)
        self.logs_list.append(log_line)
        # Limit log display memory to 1000 lines
        if len(self.logs_list) > 1000:
            self.logs_list.pop(0)
        # Safe GUI update
        try:
            self.log_edit.PlainText = "\n".join(self.logs_list)
            # Scroll to end (implicit in setting PlainText in UIManager)
        except Exception:
            pass

    def format_size(self, size_bytes):
        if size_bytes == 0:
            return "0 B"
        size_name = ("B", "KB", "MB", "GB", "TB")
        i = int(math.floor(math.log(size_bytes, 1024)))
        p = math.pow(1024, i)
        s = round(size_bytes / p, 2)
        return f"{s} {size_name[i]}"

    def parse_resolve_path(self, resolve_path):
        """
        Parses a file path returned by Resolve.
        If it's an image sequence (e.g. '/path/to/seq/image.[0001-0100].exr'),
        returns a list of individual frame paths on disk, and a flag indicating it is a sequence.
        """
        if not resolve_path:
            return [], False
            
        match = re.search(r'(.*)\[(\d+)-(\d+)\](.*)', resolve_path)
        if match:
            prefix, start_str, end_str, suffix = match.groups()
            start = int(start_str)
            end = int(end_str)
            
            # Determine padding style based on the starting frame width
            if start_str.startswith('0') and len(start_str) > 1:
                padding = len(start_str)
            elif len(start_str) == len(end_str):
                padding = len(start_str)
            else:
                padding = 0
                
            files = []
            for frame in range(start, end + 1):
                frame_str = str(frame).zfill(padding) if padding > 0 else str(frame)
                files.append(f"{prefix}{frame_str}{suffix}")
            return files, True
        else:
            return [resolve_path], False

    def scan_media_item(self, resolve_path):
        """
        Scans disk files for the resolve path.
        Returns (existing_files, total_size, missing_files, is_sequence)
        """
        files, is_sequence = self.parse_resolve_path(resolve_path)
        existing_files = []
        missing_files = []
        total_size = 0
        
        if is_sequence and files:
            # Optimize sequence scanning by caching directory contents
            parent_dir = os.path.dirname(files[0])
            if os.path.exists(parent_dir):
                try:
                    dir_cache = {e.name: e.stat().st_size for e in os.scandir(parent_dir) if e.is_file()}
                    for f in files:
                        basename = os.path.basename(f)
                        if basename in dir_cache:
                            existing_files.append(f)
                            total_size += dir_cache[basename]
                        else:
                            missing_files.append(f)
                except Exception:
                    # Fallback to standard check if scandir fails
                    for f in files:
                        if os.path.exists(f):
                            existing_files.append(f)
                            total_size += os.path.getsize(f)
                        else:
                            missing_files.append(f)
            else:
                missing_files = files
        else:
            # Standard single file check
            for f in files:
                if os.path.exists(f):
                    existing_files.append(f)
                    total_size += os.path.getsize(f)
                else:
                    missing_files.append(f)
                
        return existing_files, total_size, missing_files, is_sequence

    def get_safe_relative_path(self, abs_path):
        """
        Generates a clean relative path from absolute path that doesn't escape the target folder.
        """
        abs_path = os.path.abspath(abs_path)
        
        # Handle macOS external volume paths
        if abs_path.startswith('/Volumes/'):
            parts = abs_path.split(os.sep)
            if len(parts) > 3:
                return os.path.join(*parts[3:])
            else:
                return parts[-1]
                
        # Handle user home directory paths
        user_home = os.path.expanduser('~')
        if abs_path.startswith(user_home):
            return abs_path[len(user_home):].lstrip(os.sep)
            
        # Fallback: strip leading directory separator
        return abs_path.lstrip(os.sep)

    def resolve_sequence_collision(self, dest_dir, prefix, suffix, start_frame, end_frame, padding):
        """
        Alters sequence prefix in case of name collision in destination directory.
        """
        base_prefix = os.path.basename(prefix)
        counter = 1
        current_base_prefix = base_prefix
        
        while True:
            collision = False
            for frame in range(start_frame, end_frame + 1):
                frame_str = str(frame).zfill(padding) if padding > 0 else str(frame)
                test_file = os.path.join(dest_dir, f"{current_base_prefix}{frame_str}{suffix}")
                if os.path.exists(test_file):
                    collision = True
                    break
            
            if not collision:
                return os.path.join(dest_dir, current_base_prefix)
                
            if base_prefix.endswith('.'):
                current_base_prefix = f"{base_prefix[:-1]}_{counter}."
            else:
                current_base_prefix = f"{base_prefix}_{counter}"
            counter += 1

    def resolve_file_collision(self, dest_file):
        """
        Appends number suffix in case of single file collision in destination directory.
        """
        if not os.path.exists(dest_file):
            return dest_file
            
        dir_name, file_name = os.path.split(dest_file)
        base_name, ext = os.path.splitext(file_name)
        counter = 1
        while True:
            new_file_name = f"{base_name}_{counter}{ext}"
            new_dest = os.path.join(dir_name, new_file_name)
            if not os.path.exists(new_dest):
                return new_dest
            counter += 1

    def is_same_drive(self, path1, path2):
        try:
            p1 = os.path.dirname(path1)
            p2 = os.path.dirname(path2)
            while not os.path.exists(p2):
                p2 = os.path.dirname(p2)
                if not p2 or p2 == '/':
                    break
            return os.stat(p1).st_dev == os.stat(p2).st_dev
        except Exception:
            return False

    def mark_directory_as_protected(self, directory):
        """Places a hidden identifier file to mark this folder as a consolidated archive."""
        if not directory or not os.path.exists(directory):
            return
        marker_path = os.path.join(directory, ".davinci_media_archive")
        try:
            with open(marker_path, 'w') as f:
                f.write("This directory was consolidated by DaVinci Resolve Move & Relink Toolkit.\n")
                f.write("This file protects media herein from being deleted by subsequent script runs.")
        except Exception as e:
            self.log_message(f"Warning: Could not write archive marker to {directory}: {str(e)}", "DEBUG")

    def is_in_protected_archive(self, file_path):
        """Scans parent directories to see if this file lives inside a protected archive."""
        if not file_path:
            return False
            
        current_dir = os.path.dirname(os.path.abspath(file_path))
        while current_dir and current_dir != '/' and current_dir != '\\':
            if os.path.exists(os.path.join(current_dir, ".davinci_media_archive")):
                return True
            parent = os.path.dirname(current_dir)
            if parent == current_dir:
                break
            current_dir = parent
            
        return False

    def copy_file_chunked(self, src, dst, progress_callback):
        """
        Copies a file in 4MB chunks and invokes progress_callback(bytes_written).
        Provides thread check-in for cancellation.
        """
        buffer_size = 4 * 1024 * 1024  # 4MB buffer
        
        try:
            with open(src, 'rb') as fsrc:
                with open(dst, 'wb') as fdst:
                    while True:
                        if self.is_cancelled:
                            raise InterruptedError("Process cancelled by user.")
                        buf = fsrc.read(buffer_size)
                        if not buf:
                            break
                        fdst.write(buf)
                        progress_callback(len(buf))
        except InterruptedError:
            if os.path.exists(dst):
                try:
                    os.remove(dst)
                except Exception:
                    pass
            raise
                    
        shutil.copystat(src, dst)

    def cache_project_bins(self, folder, current_path):
        """
        Builds a map of clip UIDs to their media pool bin path list.
        """
        # Add clips in current folder
        for clip in folder.GetClipList():
            self.clip_uid_to_bin_path[clip.GetUniqueId()] = current_path
            
        # Recurse subfolders
        for subfolder in folder.GetSubFolderList():
            subfolder_path = current_path + [subfolder.GetName()]
            self.cache_project_bins(subfolder, subfolder_path)

    def build_ui(self):
        # Native Resolve UI styles matching the dark system theme with sleek accents
        stylesheet = """
        QWidget {
            background-color: #1e1e1e;
            color: #dcdcdc;
            font-family: "SF Pro Text", "Segoe UI", Arial, sans-serif;
            font-size: 12px;
        }
        QLineEdit {
            background-color: #111111;
            border: 1px solid #333333;
            border-radius: 4px;
            padding: 5px;
            color: #ffffff;
        }
        QLineEdit:focus {
            border: 1px solid #d89f38;
        }
        QComboBox {
            background-color: #2e2e2e;
            border: 1px solid #444444;
            border-radius: 4px;
            padding: 4px 8px;
            color: #ffffff;
        }
        QComboBox:hover {
            background-color: #383838;
        }
        QPushButton {
            background-color: #2e2e2e;
            border: 1px solid #444444;
            border-radius: 4px;
            padding: 6px 12px;
            color: #dcdcdc;
            font-weight: bold;
        }
        QPushButton:hover {
            background-color: #383838;
            border: 1px solid #555555;
            color: #ffffff;
        }
        QPushButton:pressed {
            background-color: #181818;
        }
        QPushButton:disabled {
            background-color: #1a1a1a;
            color: #666666;
            border: 1px solid #282828;
        }
        QPushButton#StartBtn {
            background-color: #d89f38;
            color: #151515;
            border: 1px solid #b68224;
        }
        QPushButton#StartBtn:hover {
            background-color: #e5af4b;
        }
        QPushButton#StartBtn:pressed {
            background-color: #bf8d2f;
        }
        QPushButton#CleanBtn {
            background-color: #8c2525;
            color: #ffffff;
            border: 1px solid #6b1818;
        }
        QPushButton#CleanBtn:hover {
            background-color: #b23030;
        }
        QPushButton#CleanBtn:pressed {
            background-color: #6d1c1c;
        }
        QTreeWidget {
            background-color: #141414;
            border: 1px solid #333333;
            border-radius: 4px;
            color: #dcdcdc;
            gridline-color: #252525;
        }
        QTreeWidget::item {
            padding: 4px;
            border-bottom: 1px solid #1a1a1a;
        }
        QTreeWidget::item:hover {
            background-color: #222222;
        }
        QTreeWidget::item:selected {
            background-color: #323232;
            color: #ffffff;
        }
        QHeaderView::section {
            background-color: #282828;
            color: #9c9c9c;
            padding: 5px;
            font-weight: bold;
            border: 0px;
            border-bottom: 2px solid #3e3e3e;
        }
        QProgressBar {
            border: 1px solid #333333;
            border-radius: 4px;
            background-color: #111111;
            text-align: center;
            color: #ffffff;
            font-weight: bold;
        }
        QProgressBar::chunk {
            background-color: #d89f38;
            border-radius: 3px;
        }
        QTextEdit {
            background-color: #111111;
            border: 1px solid #2e2e2e;
            border-radius: 4px;
            font-family: "Courier New", monospace;
            font-size: 11px;
            color: #a4a4a4;
        }
        QCheckBox {
            spacing: 5px;
        }
        QCheckBox::indicator {
            width: 14px;
            height: 14px;
            background-color: #2e2e2e;
            border: 1px solid #444444;
            border-radius: 3px;
        }
        QCheckBox::indicator:checked {
            background-color: #d89f38;
            border: 1px solid #b68224;
            image: url(menu_check.png); /* Fallback */
        }
        """

        win_id = "com.davinci.media.moveandrelink"
        
        # Close existing window instance if running
        existing = ui.FindWindow(win_id)
        if existing:
            existing.Close()

        self.win = dispatcher.AddWindow({
            'ID': win_id,
            'Geometry': [100, 100, 850, 680],
            'WindowTitle': 'DaVinci Resolve Move & Relink Media Toolkit',
            'StyleSheet': stylesheet
        }, ui.VGroup({'Spacing': 10, 'Margin': 15}, [
            # Config Panel
            ui.HGroup({'Weight': 0, 'Spacing': 10}, [
                ui.VGroup({'Weight': 0.5, 'Spacing': 6}, [
                    ui.Label({'Text': '1. Scan Scope', 'StyleSheet': 'font-weight: bold; color: #d89f38;'}),
                    ui.ComboBox({'ID': 'ScopeCombo'}),
                    
                    ui.Label({'Text': '2. Destination Folder', 'StyleSheet': 'font-weight: bold; color: #d89f38;'}),
                    ui.HGroup({'Weight': 0, 'Spacing': 6}, [
                        ui.LineEdit({'ID': 'DestEdit', 'PlaceholderText': 'Choose target directory...', 'ReadOnly': False, 'Weight': 0.85}),
                        ui.Button({'ID': 'BrowseBtn', 'Text': 'Browse...', 'Weight': 0.15})
                    ]),
                    ui.CheckBox({'ID': 'ProjectFolderCheck', 'Text': 'Auto-append project name to folder', 'Checked': True})
                ]),
                ui.VGroup({'Weight': 0.5, 'Spacing': 6}, [
                    ui.Label({'Text': '3. Operation Mode', 'StyleSheet': 'font-weight: bold; color: #d89f38;'}),
                    ui.ComboBox({'ID': 'OpCombo'}),
                    
                    ui.Label({'Text': '4. File Structure', 'StyleSheet': 'font-weight: bold; color: #d89f38;'}),
                    ui.ComboBox({'ID': 'StructCombo'})
                ])
            ]),
            
            # Divider line
            ui.Label({'Text': '', 'StyleSheet': 'background-color: #333333; max-height: 1px; min-height: 1px;'}),
            
            # Control row
            ui.HGroup({'Weight': 0, 'Spacing': 10}, [
                ui.Button({'ID': 'ScanBtn', 'Text': 'Scan Project', 'Weight': 0.20}),
                ui.Button({'ID': 'StartBtn', 'Text': 'Start Process', 'Weight': 0.20}),
                ui.Button({'ID': 'CleanBtn', 'Text': 'Step 2: Clean Up', 'Weight': 0.20}),
                ui.Button({'ID': 'SaveLogBtn', 'Text': 'Save Log', 'Weight': 0.15}),
                ui.CheckBox({'ID': 'DryRunCheck', 'Text': 'Dry Run', 'Checked': True, 'Weight': 0.25})
            ]),
            
            # Summary stats
            ui.Label({'ID': 'SummaryLabel', 'Text': 'Select scope and destination folder, then click Scan Project.', 'StyleSheet': 'color: #a0a0a0; font-style: italic;'}),
            
            # Media Tree View
            ui.Tree({
                'ID': 'MediaTree',
                'HeaderHidden': False,
                'Weight': 0.55
            }),
            
            # Progress Bar
            ui.Slider({
                'ID': 'ProgressBar',
                'Minimum': 0,
                'Maximum': 100,
                'Value': 0,
                'Weight': 0
            }),
            
            # Logging Box
            ui.TextEdit({
                'ID': 'LogEdit',
                'PlaceholderText': 'Process output logging will appear here...',
                'ReadOnly': True,
                'Weight': 0.25
            })
        ]))

        # Cache widgets
        items = self.win.GetItems()
        self.scope_combo = items['ScopeCombo']
        self.op_combo = items['OpCombo']
        self.struct_combo = items['StructCombo']
        self.dest_edit = items['DestEdit']
        self.project_folder_check = items['ProjectFolderCheck']
        self.scan_btn = items['ScanBtn']
        self.start_btn = items['StartBtn']
        self.clean_btn = items['CleanBtn']
        self.save_log_btn = items['SaveLogBtn']
        self.dry_run_check = items['DryRunCheck']
        self.summary_label = items['SummaryLabel']
        self.media_tree = items['MediaTree']
        self.progress_bar = items['ProgressBar']
        self.log_edit = items['LogEdit']

        # Disable clean button initially
        self.clean_btn.Enabled = False

        # Populate combos
        self.scope_combo.AddItem("Entire Project")
        self.scope_combo.AddItem("Selected Bins")
        self.scope_combo.AddItem("Active Timeline")
        
        self.op_combo.AddItem("Safe Move (2-Step Copy-Relink-Confirm)")
        self.op_combo.AddItem("Direct Move (Low Storage Mode)")
        self.op_combo.AddItem("Copy Only (No Deletion)")
        
        self.struct_combo.AddItem("Mirror Media Pool Bins")
        self.struct_combo.AddItem("Preserve Original Directory Structure")
        self.struct_combo.AddItem("Consolidate (Flatten in Target Folder)")

        # Setup columns for Tree view
        self.media_tree.SetHeaderLabels(['Clip Name', 'Format', 'Size', 'Current Location', 'New Target Location', 'Status'])
        self.media_tree.ColumnWidth[0] = 160
        self.media_tree.ColumnWidth[1] = 60
        self.media_tree.ColumnWidth[2] = 80
        self.media_tree.ColumnWidth[3] = 200
        self.media_tree.ColumnWidth[4] = 200
        self.media_tree.ColumnWidth[5] = 100

        # Connect events
        self.win.On[win_id].Close = self.on_close
        self.win.On.BrowseBtn.Clicked = self.on_browse
        self.win.On.ProjectFolderCheck.Clicked = self.on_project_folder_check
        self.win.On.ScanBtn.Clicked = self.on_scan
        self.win.On.StartBtn.Clicked = self.on_start
        self.win.On.CleanBtn.Clicked = self.on_clean
        self.win.On.SaveLogBtn.Clicked = self.on_save_log

        # Welcome message
        self.log_message("DaVinci Resolve Move & Relink Media Toolkit loaded successfully.")
        self.log_message("Warning: UI Manager requires DaVinci Resolve Studio.")

    def on_close(self, ev):
        self.is_cancelled = True
        dispatcher.ExitLoop()

    def on_project_folder_check(self, ev):
        current = self.dest_edit.Text
        if not current:
            return
            
        try:
            project = resolve.GetProjectManager().GetCurrentProject()
            if project:
                project_name = re.sub(r'[\\/*?:"<>|]', "", project.GetName())
                
                if self.project_folder_check.Checked:
                    if not current.endswith(project_name):
                        self.dest_edit.Text = os.path.join(current, project_name)
                else:
                    if current.endswith(project_name):
                        self.dest_edit.Text = os.path.dirname(current)
        except Exception:
            pass

    def on_save_log(self, ev):
        dest = self.dest_edit.Text
        if not dest or not os.path.exists(dest):
            self.log_message("Cannot save log: Please select and create a valid destination folder first.", "ERROR")
            return
            
        try:
            log_file = os.path.join(dest, "move_and_relink_log.txt")
            with open(log_file, "w") as f:
                f.write(self.log_edit.PlainText)
            self.log_message(f"Log successfully saved to {log_file}", "INFO")
        except Exception as e:
            self.log_message(f"Failed to save log: {str(e)}", "ERROR")

    def on_browse(self, ev):
        folder = fusion.RequestDir()
        if folder:
            folder = str(folder)
            if getattr(self.project_folder_check, "Checked", False):
                try:
                    project = resolve.GetProjectManager().GetCurrentProject()
                    if project:
                        project_name = re.sub(r'[\\/*?:"<>|]', "", project.GetName())
                        folder = os.path.join(folder, project_name)
                except Exception:
                    pass
                    
            self.dest_edit.Text = folder
            self.log_message(f"Selected destination directory: {folder}")
            # Refresh disk usage if project already scanned
            self.update_summary_labels()

    def on_scan(self, ev):
        # Run scan on background thread to keep UI alive
        self.scan_btn.Enabled = False
        self.start_btn.Enabled = False
        self.clean_btn.Enabled = False
        self.summary_label.Text = "Scanning project media..."
        self.log_message("Scanning media pool. Please wait...")
        
        # NOTE: Do NOT use threading.Thread here. Updating UIManager widgets
        # from a background thread causes an immediate deadlock/hang in Resolve.
        self.run_scan_thread()

    def run_scan_thread(self):
        try:
            project_manager = resolve.GetProjectManager()
            project = project_manager.GetCurrentProject()
            if not project:
                self.log_message("No active project open in Resolve.", "ERROR")
                self.reset_control_buttons()
                return

            media_pool = project.GetMediaPool()
            root_folder = media_pool.GetRootFolder()
            
            # 1. Clear caches
            self.clips_data.clear()
            self.clip_uid_to_bin_path.clear()
            self.clip_tree_items.clear()
            
            # Safe UI clearing of tree widget
            self.media_tree.Clear()

            # 2. Build full bin lookup map
            self.log_message("Caching media pool bin hierarchy...")
            self.cache_project_bins(root_folder, [root_folder.GetName()])
            
            # 3. Determine scope clips list
            scope_mode = self.scope_combo.CurrentText
            scanned_clips = []
            
            if scope_mode == "Entire Project":
                # Scans all clips in the project
                scanned_clips = self.get_all_clips_in_folder(root_folder)
            elif scope_mode == "Selected Bins":
                # Scans currently selected bin recursively
                current_folder = media_pool.GetCurrentFolder()
                if current_folder:
                    self.log_message(f"Scanning selected bin recursively: {current_folder.GetName()}")
                    scanned_clips = self.get_all_clips_in_folder(current_folder)
                else:
                    self.log_message("No folder currently selected in Media Pool. Scanning Root folder.", "WARNING")
                    scanned_clips = self.get_all_clips_in_folder(root_folder)
            elif scope_mode == "Active Timeline":
                # Scans clips used in current active timeline
                timeline = project.GetCurrentTimeline()
                if not timeline:
                    self.log_message("No active timeline loaded in project.", "ERROR")
                    self.reset_control_buttons()
                    return
                self.log_message(f"Scanning active timeline tracks: {timeline.GetName()}")
                scanned_clips = self.get_timeline_clips(timeline)

            # 4. Resolve paths and check files on disk
            total_clips = len(scanned_clips)
            self.log_message(f"Scanning disk paths for {total_clips} clips...")
            
            for i, clip in enumerate(scanned_clips):
                uid = clip.GetUniqueId()
                name = clip.GetName()
                resolve_path = clip.GetClipProperty("File Path")
                
                if not resolve_path:
                    # Clip with no filepath (like generator, timeline, compound, adjustment clip)
                    continue
                    
                self.log_message(f"[{i+1}/{total_clips}] Checking: {name} -> {resolve_path}")
                try:
                    self.summary_label.Text = f"Scanning {i+1} of {total_clips}: {name}"
                except Exception:
                    pass
                    
                existing_files, size, missing, is_sequence = self.scan_media_item(resolve_path)
                
                # Check extension
                ext = "Sequence" if is_sequence else os.path.splitext(resolve_path)[1].upper().replace('.', '')
                if not ext:
                    ext = "Unknown"
                    
                bin_path = self.clip_uid_to_bin_path.get(uid, ["Master"])
                
                clip_info = {
                    'clip': clip,
                    'uid': uid,
                    'name': name,
                    'resolve_path': resolve_path,
                    'existing_files': existing_files,
                    'missing_files': missing,
                    'total_size': size,
                    'is_sequence': is_sequence,
                    'format': ext,
                    'bin_path': bin_path
                }
                
                self.clips_data.append(clip_info)
                
                # Add to UI tree widget
                tree_item = self.media_tree.NewItem()
                tree_item.Text[0] = name
                tree_item.Text[1] = ext
                tree_item.Text[2] = self.format_size(size)
                tree_item.Text[3] = resolve_path
                tree_item.Text[4] = "Not set"
                
                if len(missing) > 0 and len(existing_files) == 0:
                    tree_item.Text[5] = "Offline"
                elif len(missing) > 0:
                    tree_item.Text[5] = f"Frames Missing ({len(missing)})"
                else:
                    tree_item.Text[5] = "Scanned"
                    
                self.media_tree.AddTopLevelItem(tree_item)
                self.clip_tree_items[uid] = tree_item
                
            self.log_message(f"Scan complete. Found {len(self.clips_data)} media clips.")
            self.update_summary_labels()
            
        except Exception as e:
            self.log_message(f"Error during scan: {str(e)}", "ERROR")
            self.log_message(traceback.format_exc(), "DEBUG")
            
        self.reset_control_buttons()

    def get_all_clips_in_folder(self, folder):
        clips = []
        clips.extend(folder.GetClipList())
        for sub in folder.GetSubFolderList():
            clips.extend(self.get_all_clips_in_folder(sub))
        return clips

    def get_timeline_clips(self, timeline):
        clip_list = []
        uid_set = set()
        
        for track_type in ["video", "audio", "subtitle"]:
            track_count = timeline.GetTrackCount(track_type)
            for idx in range(1, track_count + 1):
                items = timeline.GetItemListInTrack(track_type, idx)
                if not items:
                    continue
                for item in items:
                    mp_item = item.GetMediaPoolItem()
                    if mp_item:
                        uid = mp_item.GetUniqueId()
                        if uid not in uid_set:
                            uid_set.add(uid)
                            clip_list.append(mp_item)
        return clip_list

    def reset_control_buttons(self):
        try:
            self.scan_btn.Enabled = True
            if self.is_running:
                self.start_btn.Text = "Cancel"
            else:
                self.start_btn.Text = "Start Process"
                self.start_btn.Enabled = True
        except Exception:
            pass

    def update_summary_labels(self):
        try:
            total_clips = len(self.clips_data)
            total_bytes = sum(c['total_size'] for c in self.clips_data)
            
            dest = self.dest_edit.Text
            free_space_str = "N/A (Choose folder)"
            
            if dest and os.path.exists(dest):
                try:
                    total, used, free = shutil.disk_usage(dest)
                    free_space_str = self.format_size(free)
                    
                    # Size warning check
                    if total_bytes > free:
                        self.summary_label.Text = f"Clips: {total_clips} | Size: {self.format_size(total_bytes)} | Target Free: {free_space_str} - WARNING: INSUFFICIENT DRIVE SPACE!"
                        return
                except Exception:
                    pass
                    
            self.summary_label.Text = f"Clips: {total_clips} | Transfer Size: {self.format_size(total_bytes)} | Target Free Space: {free_space_str}"
        except Exception as e:
            self.log_message(f"Error updating stats: {str(e)}", "DEBUG")

    def on_start(self, ev):
        if self.is_running:
            # Handle cancellation
            self.log_message("Cancellation requested. Stopping process at next chunk...", "WARNING")
            self.is_cancelled = True
            self.start_btn.Enabled = False
            return

        dest = self.dest_edit.Text
        if not dest:
            self.log_message("Please select a destination folder.", "ERROR")
            return
            
        if not os.path.exists(dest):
            try:
                os.makedirs(dest)
                self.log_message(f"Created destination directory: {dest}")
            except Exception as e:
                self.log_message(f"Failed to create destination directory: {str(e)}", "ERROR")
                return

        if len(self.clips_data) == 0:
            self.log_message("No clips scanned. Click 'Scan Project' first.", "ERROR")
            return

        # Start execution thread
        self.is_running = True
        self.is_cancelled = False
        self.scan_btn.Enabled = False
        self.clean_btn.Enabled = False
        self.start_btn.Text = "Cancel"
        self.progress_bar.Value = 0
        self.relinked_files.clear()
        
        # NOTE: Executing directly to avoid UI deadlocks in Resolve
        self.run_process_thread()

    def run_process_thread(self):
        try:
            target_folder = self.dest_edit.Text
            is_dry = bool(self.dry_run_check.Checked)
            op_mode = self.op_combo.CurrentText
            struct_mode = self.struct_combo.CurrentText
            
            self.log_message("="*50)
            self.log_message(f"STARTING PROCESS: Mode={op_mode} | Structure={struct_mode} | DryRun={is_dry}")
            self.log_message("="*50)

            # 1. Compute target paths and resolve collisions
            self.log_message("Calculating target directory structures and resolving collisions...")
            
            # For Preserve Structure, find common prefix among all existing source files
            all_source_files = []
            for c in self.clips_data:
                all_source_files.extend(c['existing_files'])
                
            common_prefix = ""
            if struct_mode == "Preserve Original Directory Structure" and all_source_files:
                # Find common directory prefix
                dirs = [os.path.dirname(f) for f in all_source_files]
                common_prefix = os.path.commonpath(dirs)
                self.log_message(f"Common directory prefix for media files: {common_prefix}")

            # Pre-calculate and display new paths in Tree widget
            target_folder_abs = os.path.abspath(target_folder)
            
            for c in self.clips_data:
                if len(c['existing_files']) == 0:
                    continue
                    
                src_file_abs = os.path.abspath(c['existing_files'][0])
                
                # Check for protected archive BEFORE any mapping logic
                c['is_protected'] = self.is_in_protected_archive(src_file_abs)
                if c['is_protected']:
                    self.log_message(f"[PROTECTED] Source file for '{c['name']}' is inside an existing archive. Forcing 'Copy Only'.", "WARNING")
                
                # STRICT SAFETY: If the file is already inside the target folder hierarchy, skip it entirely.
                if src_file_abs.startswith(target_folder_abs + os.sep) or src_file_abs == target_folder_abs:
                    self.log_message(f"Clip '{c['name']}' is already inside target hierarchy. Skipping.")
                    c['dest_dir'] = os.path.dirname(c['existing_files'][0])
                    c['files_mapping'] = []
                    c['new_relink_path'] = c['resolve_path']
                    c['new_display_path'] = c['resolve_path']
                    
                    tree_item = self.clip_tree_items[c['uid']]
                    tree_item.Text[4] = c['new_display_path']
                    tree_item.Text[5] = "Already in target"
                    continue
                    
                # Determine destination directory for clip
                if struct_mode == "Consolidate (Flatten in Target Folder)":
                    c_dest_dir = target_folder
                elif struct_mode == "Mirror Media Pool Bins":
                    # Discard Master/Root bin
                    rel_bin_parts = c['bin_path'][1:]
                    if rel_bin_parts:
                        c_dest_dir = os.path.join(target_folder, *rel_bin_parts)
                    else:
                        c_dest_dir = target_folder
                else: # Preserve Original Directory Structure
                    if common_prefix:
                        # Find path relative to the common prefix
                        src_dir = os.path.dirname(c['existing_files'][0])
                        try:
                            rel_dir = os.path.relpath(src_dir, common_prefix)
                            if rel_dir == '.':
                                c_dest_dir = target_folder
                            else:
                                c_dest_dir = os.path.join(target_folder, rel_dir)
                        except ValueError:
                            # In case they are on different drives on Windows, relpath fails.
                            # Fallback to safe relative path.
                            c_dest_dir = os.path.join(target_folder, self.get_safe_relative_path(src_dir))
                    else:
                        src_dir = os.path.dirname(c['existing_files'][0])
                        c_dest_dir = os.path.join(target_folder, self.get_safe_relative_path(src_dir))

                # Determine file target paths and resolve collisions
                c['dest_dir'] = c_dest_dir
                c['files_mapping'] = [] # list of (src_file, dst_file)
                
                if c['is_sequence']:
                    # Extract sequence details from Resolve File Path
                    match = re.search(r'(.*)\[(\d+)-(\d+)\](.*)', c['resolve_path'])
                    prefix, start_str, end_str, suffix = match.groups()
                    start = int(start_str)
                    end = int(end_str)
                    padding = len(start_str) if (start_str.startswith('0') or len(start_str) == len(end_str)) else 0
                    
                    # Check if already in target location (based on first frame)
                    first_f = c['existing_files'][0]
                    first_f_name = os.path.basename(first_f)
                    first_dest_f = os.path.join(c_dest_dir, first_f_name)
                    
                    if os.path.abspath(first_f) == os.path.abspath(first_dest_f):
                        c['new_relink_path'] = c['resolve_path']
                        c['new_display_path'] = c['resolve_path']
                        # files_mapping remains empty
                    else:
                        # Resolve collision on the prefix
                        resolved_prefix_path = self.resolve_sequence_collision(
                            c_dest_dir, prefix, suffix, start, end, padding
                        )
                        resolved_prefix = os.path.basename(resolved_prefix_path)
                        
                        # Map each frame
                        for f in c['existing_files']:
                            frame_num = re.search(r'(\d+)' + re.escape(suffix) + r'$', f).group(1)
                            new_f = os.path.join(c_dest_dir, f"{resolved_prefix}{frame_num}{suffix}")
                            c['files_mapping'].append((f, new_f))
                            
                        # Calculate new Resolve first-frame path for relinking
                        first_frame_num = str(start).zfill(padding) if padding > 0 else str(start)
                        c['new_relink_path'] = os.path.join(c_dest_dir, f"{resolved_prefix}{first_frame_num}{suffix}")
                        c['new_display_path'] = os.path.join(c_dest_dir, f"{resolved_prefix}[{start_str}-{end_str}]{suffix}")
                else:
                    src_file = c['existing_files'][0]
                    dest_file = os.path.join(c_dest_dir, os.path.basename(src_file))
                    
                    if os.path.abspath(src_file) == os.path.abspath(dest_file):
                        c['new_relink_path'] = c['resolve_path']
                        c['new_display_path'] = c['resolve_path']
                        # files_mapping remains empty
                    else:
                        resolved_dest = self.resolve_file_collision(dest_file)
                        c['files_mapping'].append((src_file, resolved_dest))
                        c['new_relink_path'] = resolved_dest
                        c['new_display_path'] = resolved_dest

                # Update UI Tree item
                tree_item = self.clip_tree_items[c['uid']]
                tree_item.Text[4] = c['new_display_path']

            # 2. Disk Space Check
            total_bytes = sum(c['total_size'] for c in self.clips_data)
            if not is_dry:
                try:
                    _, _, free = shutil.disk_usage(target_folder)
                    if op_mode != "Direct Move (Low Storage Mode)" and total_bytes > free:
                        self.log_message(f"Error: Drive has {self.format_size(free)} free, but files require {self.format_size(total_bytes)}.", "ERROR")
                        self.is_running = False
                        self.reset_control_buttons()
                        return
                except Exception:
                    pass

            # 3. File Operations Loop
            bytes_copied_total = 0
            success_count = 0
            fail_count = 0
            
            def chunk_copied_callback(bytes_copied):
                nonlocal bytes_copied_total
                bytes_copied_total += bytes_copied
                if total_bytes > 0:
                    percent = min(100, int((bytes_copied_total / total_bytes) * 100))
                    try:
                        self.progress_bar.Value = percent
                    except Exception:
                        pass

            for index, c in enumerate(self.clips_data):
                if self.is_cancelled:
                    break
                    
                if len(c['existing_files']) == 0:
                    self.log_message(f"Skipping offline clip: {c['name']}")
                    continue
                    
                tree_item = self.clip_tree_items[c['uid']]
                tree_item.Text[5] = "Processing..."
                self.log_message(f"Processing ({index+1}/{len(self.clips_data)}): {c['name']}")

                clip_success = True
                files_copied_for_this_clip = []
                
                if not c['files_mapping']:
                    self.log_message(f"Clip '{c['name']}' is already in target location. Skipping.")
                    tree_item.Text[5] = "Already in target"
                    success_count += 1
                    continue
                
                # Check for Direct Move + Same Drive Optimization
                use_fast_rename = False
                if op_mode == "Direct Move (Low Storage Mode)" and not is_dry:
                    use_fast_rename = all(self.is_same_drive(src, dst) for src, dst in c['files_mapping'])
                    if use_fast_rename:
                        self.log_message(f"Same-drive Move detected for '{c['name']}'. Performing instant rename.", "INFO")

                for src, dst in c['files_mapping']:
                    if self.is_cancelled:
                        clip_success = False
                        break
                        
                    if is_dry:
                        self.log_message(f"[SIMULATE] Copying file: {src} -> {dst}")
                        bytes_copied_total += os.path.getsize(src)
                        # Yield control to prevent CPU spin
                        time.sleep(0.005)
                        if total_bytes > 0:
                            percent = min(100, int((bytes_copied_total / total_bytes) * 100))
                            self.progress_bar.Value = percent
                        continue
                        
                    # Create target directory
                    try:
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                    except Exception as e:
                        self.log_message(f"Failed to create directory {os.path.dirname(dst)}: {str(e)}", "ERROR")
                        clip_success = False
                        break

                    # Copy or rename file
                    try:
                        if use_fast_rename:
                            shutil.move(src, dst)
                            # Update progress manually
                            chunk_copied_callback(os.path.getsize(dst))
                        else:
                            self.copy_file_chunked(src, dst, chunk_copied_callback)
                            
                        # Verify file exists and size matches
                        if os.path.exists(dst) and os.path.getsize(src) == os.path.getsize(dst):
                            files_copied_for_this_clip.append((src, dst))
                        else:
                            self.log_message(f"Copy size mismatch for {src}", "ERROR")
                            clip_success = False
                            break
                    except Exception as e:
                        self.log_message(f"Error copying {src} -> {dst}: {str(e)}", "ERROR")
                        clip_success = False
                        break

                # Relink clip in Resolve
                if clip_success:
                    if not c['files_mapping']:
                        self.log_message(f"Clip '{c['name']}' is already in target location. Skipping.")
                        tree_item.Text[5] = "Already in target"
                        success_count += 1
                        continue
                        
                    if is_dry:
                        self.log_message(f"[SIMULATE] Relinking clip '{c['name']}' to: {c['new_relink_path']}")
                        tree_item.Text[5] = "Success (Simulated)"
                        success_count += 1
                    else:
                        self.log_message(f"Relinking clip '{c['name']}' in Resolve...")
                        
                        # Try RelinkClips first (more robust native API)
                        try:
                            project = resolve.GetProjectManager().GetCurrentProject()
                            media_pool = project.GetMediaPool()
                            relink_ok = media_pool.RelinkClips([c['clip']], c['dest_dir'])
                        except Exception as e:
                            self.log_message(f"RelinkClips error: {str(e)}", "DEBUG")
                            relink_ok = False
                            
                        # Fallback to ReplaceClip if RelinkClips fails
                        if not relink_ok:
                            self.log_message("RelinkClips didn't succeed, trying ReplaceClip fallback...", "INFO")
                            try:
                                relink_ok = c['clip'].ReplaceClip(c['new_relink_path'])
                            except Exception as e:
                                self.log_message(f"ReplaceClip error: {str(e)}", "DEBUG")
                                relink_ok = False
                        
                        if relink_ok:
                            self.log_message(f"Relink SUCCESS for '{c['name']}'.")
                            tree_item.Text[5] = "Relinked"
                            success_count += 1
                            
                            # Cache mapping for Step 2 Clean Up or perform Direct Move Deletion
                            if c.get('is_protected', False):
                                self.log_message(f"Skipping deletion for protected archive file: '{c['name']}'.")
                            elif op_mode == "Safe Move (2-Step Copy-Relink-Confirm)":
                                for src, dst in files_copied_for_this_clip:
                                    self.relinked_files[src] = dst
                                    
                            elif op_mode == "Direct Move (Low Storage Mode)":
                                if not use_fast_rename:
                                    # Delete source files now
                                    self.log_message(f"Direct Move Deletion: Cleaning up source files for '{c['name']}'.")
                                    for src, dst in files_copied_for_this_clip:
                                        try:
                                            os.remove(src)
                                        except Exception as e:
                                            self.log_message(f"Failed to delete source file {src}: {str(e)}", "WARNING")
                        else:
                            self.log_message(f"Relink FAILED in Resolve for '{c['name']}'", "ERROR")
                            tree_item.Text[5] = "Relink Failed"
                            clip_success = False
                            
                            # Revert copies in Direct Move or Copy modes to avoid orphaned junk files
                            self.log_message("Cleaning up copied files due to relink failure...", "WARNING")
                            for src, dst in files_copied_for_this_clip:
                                try:
                                    if os.path.exists(dst):
                                        os.remove(dst)
                                except Exception:
                                    pass

                if not clip_success:
                    fail_count += 1
                    if not is_dry:
                        tree_item.Text[5] = "Failed"

            # Post-Process stats and status updates
            self.log_message("="*50)
            if self.is_cancelled:
                self.log_message("PROCESS CANCELLED BY USER.", "WARNING")
            else:
                self.log_message(f"PROCESS COMPLETE. Success: {success_count} | Failures: {fail_count}")
                if not is_dry and success_count > 0:
                    self.mark_directory_as_protected(target_folder_abs)
                
            if op_mode == "Safe Move (2-Step Copy-Relink-Confirm)" and len(self.relinked_files) > 0 and not is_dry and not self.is_cancelled:
                self.log_message("[ACTION REQUIRED] Step 1 Complete: Media copied and relinked successfully.", "INFO")
                self.log_message("Please inspect your Resolve timeline. If all files are online and correct,", "INFO")
                self.log_message("click 'Step 2: Clean Up Originals' to delete the original source files.", "INFO")
                self.clean_btn.Enabled = True
            self.log_message("="*50)

        except Exception as e:
            self.log_message(f"Process crashed: {str(e)}", "ERROR")
            self.log_message(traceback.format_exc(), "DEBUG")
            
        self.is_running = False
        self.reset_control_buttons()

    def on_clean(self, ev):
        if len(self.relinked_files) == 0:
            self.log_message("No files queued for cleanup.", "ERROR")
            return
            
        self.clean_btn.Enabled = False
        self.scan_btn.Enabled = False
        self.start_btn.Enabled = False
        
        # NOTE: Executing directly to avoid UI deadlocks in Resolve
        self.run_cleanup_thread()

    def run_cleanup_thread(self):
        try:
            self.log_message("="*50)
            self.log_message("STARTING STEP 2 CLEANUP: Deleting original source files...")
            self.log_message("="*50)
            
            deleted_count = 0
            failed_count = 0
            
            for src, dst in self.relinked_files.items():
                if os.path.exists(dst) and os.path.exists(src):
                    # Double safety check: files must match size exactly
                    if os.path.getsize(src) == os.path.getsize(dst):
                        try:
                            self.log_message(f"Deleting original file: {src}")
                            os.remove(src)
                            deleted_count += 1
                        except Exception as e:
                            self.log_message(f"Failed to delete {src}: {str(e)}", "WARNING")
                            failed_count += 1
                    else:
                        self.log_message(f"Safety skip deletion: size mismatch on {src}", "ERROR")
                        failed_count += 1
                else:
                    self.log_message(f"Safety skip deletion: target missing or original gone for {src}", "WARNING")
                    failed_count += 1
                    
            self.relinked_files.clear()
            self.log_message("="*50)
            self.log_message(f"CLEANUP COMPLETE. Files Deleted: {deleted_count} | Failed: {failed_count}")
            self.log_message("="*50)
            
        except Exception as e:
            self.log_message(f"Cleanup error: {str(e)}", "ERROR")
            
        self.reset_control_buttons()

def main():
    toolkit = ResolveMediaToolkit()
    toolkit.build_ui()
    toolkit.win.Show()
    dispatcher.RunLoop()

main()
