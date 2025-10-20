import sys
import os
import requests
import zipfile
import io
import shutil
import subprocess
import json
import tempfile
import gdown # Import gdown for Google Drive support
import re # Import regex for GDrive ID extraction
import traceback # Import traceback for better error logging

# --- External Archive Support ---
try:
    import rarfile
except ImportError:
    rarfile = None
    print("Warning: 'rarfile' library not installed. RAR file support is disabled.")

# --- PySide6 Imports ---
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QListWidget, QPushButton, QLabel, QProgressBar, QTextEdit,
    QListWidgetItem, QMessageBox, QTabWidget, QLineEdit, QFormLayout, QGroupBox
)
from PySide6.QtCore import (
    QThread, QObject, Signal, QRunnable, QThreadPool, Qt, QCoreApplication, QDateTime # Added QDateTime for logging
)

# PySide6 compatibility alias for minimal changes in class definitions
pyqtSignal = Signal

# --- Configuration Defaults ---
DEFAULT_PLUGINS_JSON_URL = "https://drive.google.com/file/d/15EEyCUF-eSWTRgwAMHUk-l8aum4qI4bm/view?usp=drive_link"
DEFAULT_PLUGINS_DIR = "plugins"
CONFIG_FILE = "config.json"
rarfile.UNRAR_TOOL = r"C:\Program Files\WinRAR\UnRAR.exe"


# Note: rarfile.UNRAR_TOOL setting needs to be outside the global scope or wrapped in an if check
# to avoid errors if rarfile is None, or if the path is invalid. I'll keep it commented out
# as it's user-specific and might fail on other systems.
# rarfile.UNRAR_TOOL = r"C:\Program Files\WinRAR\UnRAR.exe" 

# --- Concurrency Worker (QRunnable) ---

class Worker(QRunnable):
    """
    Worker thread that handles non-UI tasks (network, file I/O).
    """
    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self.fn = fn
        self.args = args
        self.kwargs = kwargs.copy()
        self.signals = self.kwargs.pop('signals', None)

    def run(self):
        # Set the thread name for clear log output
        QThread.currentThread().setObjectName("Worker")
        try:
            # Call target function with signals as first argument
            result = self.fn(self.signals, *self.args, **self.kwargs)
            if self.signals and hasattr(self.signals, 'finished'):
                self.signals.finished.emit(result)
        except Exception as e:
            if self.signals and hasattr(self.signals, 'error'):
                error_message = f"{str(e)}\n\n{traceback.format_exc()}"
                self.signals.error.emit(error_message)
            else:
                print("Worker error:", e)
                traceback.print_exc()
        finally:
            if self.signals and hasattr(self.signals, 'done'):
                self.signals.done.emit()


class WorkerSignals(QObject):
    """
    Defines the signals available from a running worker thread.
    """
    finished = pyqtSignal(object)
    error = pyqtSignal(str)
    progress = pyqtSignal(int, str)
    log = pyqtSignal(str)
    done = pyqtSignal()

# --- Main Application Logic ---

class PluginManagerApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("⚙️ Universal Plugin Manager (PySide6)")
        self.setGeometry(100, 100, 800, 700)
        
        self.threadpool = QThreadPool()
        QThread.currentThread().setObjectName("Qt mainThread")
        
        self.config = self._load_config()
        self.installed_plugins = {}
        self.plugin_data = {} # Remote plugin metadata

        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.layout = QVBoxLayout(self.central_widget)

        self.setup_ui()
        self.apply_qss()
        
        self._run_startup_diagnostics()
        self.check_local_plugins()
        self.refresh_plugin_list()
        
    # --- Config Management ---
    
    def _load_config(self):
        """Loads configuration from config.json or returns defaults."""
        default_config = {
            'json_url': DEFAULT_PLUGINS_JSON_URL,
            'plugins_dir': DEFAULT_PLUGINS_DIR
        }
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r') as f:
                    config = json.load(f)
                    # Merge with defaults to ensure all keys exist
                    # Using dictionary union operator for Python 3.9+ syntax
                    return default_config | config 
            except Exception as e:
                print(f"Error loading config file: {e}")
                return default_config
        return default_config

    def _save_config(self):
        """Saves current configuration to config.json."""
        try:
            with open(CONFIG_FILE, 'w') as f:
                json.dump(self.config, f, indent=4)
            self.log_message("✅ Settings saved successfully.")
        except Exception as e:
            self.log_message(f"❌ Failed to save settings: {e}", is_error=True)

    # --- UI Setup ---

    def setup_ui(self):
        # Header (Now above the tabs)
        header = QLabel("Universal Plugin Manager")
        header.setObjectName("header")
        self.layout.addWidget(header)
        
        # Tabs Widget
        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        self.layout.addWidget(self.tabs)
        
        # 1. Plugin Manager Tab (Existing functionality)
        self.manager_widget = self._setup_manager_tab()
        self.tabs.addTab(self.manager_widget, "📦 Manager")
        
        # 2. Launch Installed Tab (New)
        self.launch_widget = self._setup_launch_tab()
        self.tabs.addTab(self.launch_widget, "▶️ Launch")
        
        # 3. Settings Tab (New)
        self.settings_widget = self._setup_settings_tab()
        self.tabs.addTab(self.settings_widget, "⚙️ Settings")
        
        # Status and Log Area (Shared across all tabs)
        self.status_label = QLabel("Ready.")
        self.status_label.setObjectName("statusLabel")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        
        self.layout.addWidget(self.progress_bar)
        self.layout.addWidget(self.status_label)
        
        log_label = QLabel("Activity Log:")
        log_label.setObjectName("logLabel")
        self.layout.addWidget(log_label)
        
        self.log_area = QTextEdit()
        self.log_area.setReadOnly(True)
        self.log_area.setObjectName("logArea")
        self.layout.addWidget(self.log_area)
        
        # Connections
        self.plugin_list.currentRowChanged.connect(self.update_manager_buttons)
        self.installed_plugin_list.currentRowChanged.connect(self.update_launch_buttons)
        self.tabs.currentChanged.connect(self._handle_tab_change)

    def _setup_manager_tab(self):
        """Sets up the content for the Plugin Manager tab."""
        manager_page = QWidget()
        page_layout = QHBoxLayout(manager_page)
        
        # Left: Plugin List (Remote)
        self.plugin_list = QListWidget()
        self.plugin_list.setObjectName("pluginList")
        page_layout.addWidget(self.plugin_list)

        # Right: Buttons
        button_v_layout = QVBoxLayout()
        button_v_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self.refresh_btn = QPushButton("🔄 Refresh List")
        self.refresh_btn.setObjectName("refreshBtn")
        self.refresh_btn.clicked.connect(self.refresh_plugin_list)
        
        self.install_btn = QPushButton("⬇️ Install/Update")
        self.install_btn.setObjectName("installBtn")
        self.install_btn.clicked.connect(self.start_plugin_operation)

        self.manager_launch_btn = QPushButton("▶️ Launch Plugin")
        self.manager_launch_btn.setObjectName("launchBtn")
        self.manager_launch_btn.clicked.connect(self.launch_selected_plugin)

        button_v_layout.addWidget(self.refresh_btn)
        button_v_layout.addWidget(self.install_btn)
        button_v_layout.addWidget(self.manager_launch_btn)
        button_v_layout.addStretch(1) # Push buttons to the top

        page_layout.addLayout(button_v_layout)

        # Initial button state
        self.install_btn.setEnabled(False)
        self.manager_launch_btn.setEnabled(False)
        
        return manager_page

    def _setup_launch_tab(self):
        """Sets up the content for the Launch Installed tab."""
        launch_page = QWidget()
        page_layout = QHBoxLayout(launch_page)
        
        # Left: Installed Plugin List (Local)
        self.installed_plugin_list = QListWidget()
        self.installed_plugin_list.setObjectName("installedPluginList")
        page_layout.addWidget(self.installed_plugin_list)

        # Right: Launch Controls
        launch_v_layout = QVBoxLayout()
        launch_v_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        
        launch_label = QLabel("Quick Launch:")
        launch_label.setObjectName("launchLabel")
        
        self.launch_only_btn = QPushButton("🚀 LAUNCH")
        self.launch_only_btn.setObjectName("launchOnlyBtn")
        self.launch_only_btn.clicked.connect(lambda: self.launch_selected_plugin(from_launch_tab=True))
        
        self.uninstall_btn = QPushButton("🗑️ Uninstall")
        self.uninstall_btn.setObjectName("uninstallBtn")
        self.uninstall_btn.clicked.connect(self.uninstall_selected_plugin)

        launch_v_layout.addWidget(launch_label)
        launch_v_layout.addWidget(self.launch_only_btn)
        launch_v_layout.addWidget(self.uninstall_btn)
        launch_v_layout.addStretch(1)

        page_layout.addLayout(launch_v_layout)
        
        # Initial button state
        self.launch_only_btn.setEnabled(False)
        self.uninstall_btn.setEnabled(False)
        
        return launch_page
        
    def _setup_settings_tab(self):
        """Sets up the content for the Settings tab."""
        settings_page = QWidget()
        main_layout = QVBoxLayout(settings_page)
        
        # Configuration Group Box
        config_group = QGroupBox("Configuration Paths")
        config_group.setObjectName("configGroup")
        config_layout = QFormLayout(config_group)
        
        # JSON URL Setting
        self.json_url_input = QLineEdit(self.config['json_url'])
        # Removed textChanged connect to update config only on save
        config_layout.addRow(QLabel("Plugins JSON URL:"), self.json_url_input)

        # Plugins Directory Setting
        self.plugins_dir_input = QLineEdit(self.config['plugins_dir'])
        # Removed textChanged connect to update config only on save
        config_layout.addRow(QLabel("Plugins Directory:"), self.plugins_dir_input)
        
        # Save Button
        self.save_config_btn = QPushButton("💾 Save Settings")
        self.save_config_btn.setObjectName("saveConfigBtn")
        self.save_config_btn.clicked.connect(self._save_config_and_restart)
        
        main_layout.addWidget(config_group)
        main_layout.addWidget(self.save_config_btn)
        main_layout.addStretch(1)
        
        return settings_page

    def _save_config_and_restart(self):
        """Saves config and recommends app restart."""
        self.config['json_url'] = self.json_url_input.text()
        self.config['plugins_dir'] = self.plugins_dir_input.text()
        self._save_config()
        
        QMessageBox.information(
            self, 
            "Settings Saved", 
            "Settings have been saved. Please **restart the application** for changes to the Plugins Directory or JSON URL to take full effect.",
            QMessageBox.StandardButton.Ok
        )
        self.log_message("Please restart the app to apply all new configuration changes.", to_log=True)


    def apply_qss(self):
        """Applies custom QSS for a modern dark theme."""
        qss = """
        QMainWindow { background-color: #1e1e1e; }
        #header {
            font-size: 28px; font-weight: bold; color: #4CAF50; 
            padding: 10px; margin-bottom: 10px; 
        }
        QTabWidget::pane { 
            border: 1px solid #333; 
            background: #252525; 
            border-radius: 8px;
        }
        QTabBar::tab {
            background: #333; color: #ddd; padding: 10px 15px; 
            border-top-left-radius: 8px; border-top-right-radius: 8px;
        }
        QTabBar::tab:selected {
            background: #4CAF50; color: #1e1e1e; font-weight: bold;
        }
        
        /* List Widgets */
        #pluginList, #installedPluginList {
            background: #252525; border: 1px solid #444; color: #ddd; 
            font-size: 14px; min-height: 200px;
        }
        QListWidget::item {
            padding: 8px; margin: 2px; border-radius: 5px;
        }
        QListWidget::item:selected {
            background: #3a3a3a; border-left: 3px solid #4CAF50;
        }
        
        /* Buttons */
        QPushButton {
            background-color: #333; color: #fff; border: 1px solid #555;
            padding: 10px 15px; font-size: 14px; border-radius: 8px; min-height: 40px;
        }
        QPushButton:hover { background-color: #444; border-color: #4CAF50; }
        QPushButton:pressed { background-color: #222; }
        QPushButton:disabled { background-color: #151515; color: #777; border-color: #333; }
        
        #refreshBtn { background-color: #2c3e50; border-color: #3498db; }
        #installBtn { background-color: #27ae60; border-color: #2ecc71; }
        #manager_launch_btn, #launchOnlyBtn { background-color: #9b59b6; border-color: #be90d7; }
        #uninstallBtn { background-color: #c0392b; border-color: #e74c3c; }
        #saveConfigBtn { background-color: #f39c12; border-color: #f1c40f; }

        /* Progress, Log, Status */
        QProgressBar { border: 1px solid #4CAF50; border-radius: 5px; text-align: center; height: 15px; background-color: #333; color: #ddd; }
        QProgressBar::chunk { background-color: #4CAF50; border-radius: 4px; }
        #logArea { background-color: #111; color: #eee; border: 1px solid #444; font-family: monospace; }
        #statusLabel, #logLabel, #launchLabel, QGroupBox QLabel { color: #aaa; margin-top: 5px; }
        
        /* Settings Inputs */
        QLineEdit { background-color: #2f2f2f; color: #ddd; border: 1px solid #444; padding: 5px; border-radius: 5px; }
        QGroupBox { border: 1px solid #444; margin-top: 10px; padding-top: 10px; border-radius: 8px; }
        QGroupBox::title { color: #fff; subcontrol-origin: margin; left: 10px; padding: 0 3px; }
        """
        self.setStyleSheet(qss)

    # --- Utility & Event Handlers ---
    
    def _handle_tab_change(self, index):
        """Called when the user switches tabs."""
        if self.tabs.widget(index) == self.launch_widget:
            # Refresh the local launch list when the launch tab is selected
            self.check_local_plugins()
            self._update_installed_list_ui()
            self.update_launch_buttons()
    
    def update_config(self, key, value):
        """Updates a configuration value in the runtime dict."""
        self.config[key] = value

    def check_local_plugins(self):
        """Scans the local plugins directory to update the list of installed plugins."""
        self.installed_plugins = {}
        plugins_dir = self.config['plugins_dir']
        
        if not os.path.exists(plugins_dir):
            os.makedirs(plugins_dir)
            self.log_message(f"Created local plugin directory: '{plugins_dir}'")
            return
            
        for name in os.listdir(plugins_dir):
            path = os.path.join(plugins_dir, name)
            if os.path.isdir(path):
                # Check for metadata or assume installed
                self.installed_plugins[name] = True
        
        self.log_message(f"Local scan complete. Found {len(self.installed_plugins)} installed plugin folders.")
        self._update_installed_list_ui()

    def _update_installed_list_ui(self):
        """Updates the installed list widget on the Launch tab."""
        self.installed_plugin_list.clear()
        
        if not self.installed_plugins:
            QListWidgetItem("No plugins installed yet.", self.installed_plugin_list)
            return

        for plugin_id in self.installed_plugins:
            # Try to get remote metadata for rich display
            metadata = self.plugin_data.get(plugin_id, {})
            name = metadata.get('name', plugin_id)
            version = metadata.get('version', 'N/A')
            
            item_text = f"{name} (v{version})"
            item = QListWidgetItem(item_text, self.installed_plugin_list)
            item.setData(Qt.ItemDataRole.UserRole, plugin_id)
            
    def update_manager_buttons(self):
        """Updates the state of buttons on the Manager tab based on selection."""
        selected_item = self.plugin_list.currentItem()
        is_selected = selected_item is not None
        
        self.install_btn.setEnabled(is_selected)
        
        if is_selected:
            plugin_id = selected_item.data(Qt.ItemDataRole.UserRole)
            is_installed = plugin_id in self.installed_plugins
            self.install_btn.setText("⬇️ Install/Update")
            
            # Allow launching if installed
            self.manager_launch_btn.setEnabled(is_installed)
        else:
            self.manager_launch_btn.setEnabled(False)

    def update_launch_buttons(self):
        """Updates the state of buttons on the Launch tab based on selection."""
        selected_item = self.installed_plugin_list.currentItem()
        is_selected = selected_item is not None
        
        self.launch_only_btn.setEnabled(is_selected)
        self.uninstall_btn.setEnabled(is_selected)


    # --- Core Manager Methods (fetch, install, update) ---
    
    def refresh_plugin_list(self):
        """Starts the asynchronous process of fetching the remote plugins.json."""
        self.set_ui_busy(True, "Fetching remote plugin list...")
        
        signals = WorkerSignals()
        signals.finished.connect(self._handle_refresh_success)
        signals.error.connect(self._handle_error)
        signals.log.connect(self._handle_log_from_worker)

        # Pass the current URL from config to the worker
        worker = Worker(self._fetch_remote_plugins, url=self.config['json_url'], signals=signals)
        self.threadpool.start(worker)

    def _fetch_remote_plugins(self, signals, url):
        """Worker function to fetch the JSON from the web."""
        signals.log.emit(f"Attempting to fetch data from: {url}")
        
        gdrive_match = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
        
        if gdrive_match:
            gdrive_id = gdrive_match.group(1)
            signals.log.emit(f"Detected Google Drive ID: {gdrive_id}. Using gdown.")
            
            temp_json_path = None
            try:
                # Use mkstemp to get a clean path and close the file descriptor immediately
                fd, temp_json_path = tempfile.mkstemp(suffix=".json")
                os.close(fd) 
                
                # gdown to download the file by ID
                gdown.download(id=gdrive_id, output=temp_json_path, quiet=True, fuzzy=True)
                
                with open(temp_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                return data
            finally:
                if temp_json_path and os.path.exists(temp_json_path):
                    os.remove(temp_json_path)
        else:
            signals.log.emit("Using direct requests.get().")
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            data = response.json()
            return data

    def _handle_refresh_success(self, data):
        """Updates the UI with the fetched plugin data."""
        self.log_message("UI: Entering refresh success handler to update list.", to_log=True)
        self.plugin_data = data
        self.plugin_list.clear()
        
        if not isinstance(data, dict):
            self.log_message(f"UI Update Failed: Fetched data is not a dictionary ({type(data)}).", is_error=True)
            self.set_ui_busy(False, "Refresh failed: Invalid remote data.")
            return
            
        if not data:
            self.log_message("No plugin entries found in the remote configuration.", is_error=False)
            
        for plugin_id, metadata in self.plugin_data.items():
            is_installed = plugin_id in self.installed_plugins
            status = "Installed" if is_installed else "Not Installed"
            
            download_source = "Google Drive" if metadata.get('gdrive_id') else "Direct URL"
            archive_type = metadata.get('archive_format', 'zip').upper() # Get format for display
            
            item_text = (
                f"{metadata.get('name', plugin_id)} (v{metadata.get('version', 'N/A')})\n"
                f"{metadata.get('description', 'No description available.')}\n"
                f"Source: {download_source} ({archive_type}) | Status: {status}"
            )
            
            item = QListWidgetItem()
            item.setText(item_text)
            item.setData(Qt.ItemDataRole.UserRole, plugin_id)
            self.plugin_list.addItem(item)
            
        self.log_message(f"Successfully rendered {len(self.plugin_data)} remote plugins to the list.")
        self.set_ui_busy(False, "Refresh complete.")
        self.update_manager_buttons()
        # Also refresh the launch list if it was open
        self._update_installed_list_ui()

    def start_plugin_operation(self):
        """Starts the install/update process for the selected plugin from the Manager tab."""
        selected_item = self.plugin_list.currentItem()
        if not selected_item:
            self.log_message("Please select a plugin first.")
            return

        plugin_id = selected_item.data(Qt.ItemDataRole.UserRole)
        metadata = self.plugin_data.get(plugin_id)
        
        if not metadata:
            self.log_message(f"Error: Metadata for {plugin_id} not found.")
            return

        self.set_ui_busy(True, f"Installing {metadata['name']}...")
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(0)
        
        signals = WorkerSignals()
        signals.progress.connect(self.update_progress)
        signals.finished.connect(self._handle_install_success)
        signals.error.connect(self._handle_error)
        signals.log.connect(self._handle_log_from_worker)

        # Pass plugin_id, metadata, and the current plugins directory
        worker = Worker(
            self._install_plugin, 
            plugin_id, 
            metadata, 
            plugins_dir=self.config['plugins_dir'],
            signals=signals
        )
        self.threadpool.start(worker)

    def _install_plugin(self, signals, plugin_id, metadata, plugins_dir):
        """
        Worker function to download and extract the plugin, handling ZIP, RAR, and EXE.
        
        This method has been fixed and consolidated into a single, clean try/except/finally block.
        """
        destination_dir = os.path.join(plugins_dir, plugin_id)
        temp_archive_path = None
        archive_format = metadata.get('archive_format', 'zip').lower()

        if archive_format == 'rar' and rarfile is None:
            raise Exception("Cannot install RAR file: 'rarfile' Python library is missing.")

        try:
            # Create temp file path
            fd, temp_archive_path = tempfile.mkstemp()
            os.close(fd)

            # --- Download ---
            gdrive_id = metadata.get('gdrive_id')
            if gdrive_id:
                signals.log.emit(f"Downloading from Google Drive (ID: {gdrive_id})...")
                # gdown doesn't easily report progress, so use a fixed 50%
                gdown.download(id=gdrive_id, output=temp_archive_path, quiet=True)
                signals.progress.emit(50, "Download complete.")
            else:
                url = metadata.get('download_url')
                if not url:
                    raise ValueError("Plugin metadata missing 'download_url' or 'gdrive_id'.")
                
                signals.log.emit(f"Downloading from URL: {url}")
                with open(temp_archive_path, 'wb') as tmp_file:
                    response = requests.get(url, stream=True, timeout=30)
                    response.raise_for_status()
                    total_size = int(response.headers.get('content-length', 0))
                    downloaded_size = 0
                    for chunk in response.iter_content(8192):
                        if chunk:
                            tmp_file.write(chunk)
                            downloaded_size += len(chunk)
                            if total_size > 0:
                                progress = 5 + int((downloaded_size / total_size) * 45)
                                signals.progress.emit(progress, f"Downloading: {downloaded_size/1024/1024:.2f}MB of {total_size/1024/1024:.2f}MB")
                signals.progress.emit(50, "Download complete.")

            # --- Extract / Install ---
            if os.path.exists(destination_dir):
                shutil.rmtree(destination_dir)
            os.makedirs(destination_dir)
            signals.log.emit(f"Extraction target created: {destination_dir}")

            if archive_format == 'zip':
                with zipfile.ZipFile(temp_archive_path, 'r') as zf:
                    files = zf.namelist()
                    if not files:
                        raise Exception("ZIP archive is empty.")
                    signals.log.emit(f"Extracting {len(files)} files (ZIP)...")
                    for i, file_name in enumerate(files):
                        # Use io.BytesIO for in-memory extraction for better progress reporting
                        zf.extract(file_name, destination_dir) 
                        progress = 50 + int(((i + 1) / len(files)) * 50)
                        signals.progress.emit(progress, f"Extracting {i+1}/{len(files)}...")

            elif archive_format == 'rar':
                if rarfile is None:
                    # Should be caught by initial check, but good for redundancy
                    raise Exception("RAR support is disabled. Install 'rarfile' and 'unrar'.")
                
                with rarfile.RarFile(temp_archive_path, 'r') as rf:
                    files = rf.namelist()
                    if not files:
                        raise Exception("RAR archive is empty.")
                    signals.log.emit(f"Extracting {len(files)} files (RAR)...")
                    for i, file_name in enumerate(files):
                        rf.extract(file_name, destination_dir)
                        progress = 50 + int(((i + 1) / len(files)) * 50)
                        signals.progress.emit(progress, f"Extracting {i+1}/{len(files)}...")
            
            elif archive_format == 'exe':
                # For EXE, just move the downloaded file into plugin folder
                exe_name = metadata.get('main_script', f"{plugin_id}.exe")
                destination_path = os.path.join(destination_dir, exe_name)
                shutil.move(temp_archive_path, destination_path)
                temp_archive_path = None  # Avoid deletion in finally block
                signals.progress.emit(100, "Installation finished.")
                signals.log.emit(f"Executable '{plugin_id}' installed at {destination_path}")
                return plugin_id

            else:
                raise Exception(f"Unsupported archive format '{archive_format}'")

            signals.progress.emit(100, "Installation finished.")
            signals.log.emit(f"Plugin '{plugin_id}' installed successfully into {destination_dir}")
            return plugin_id

        except (zipfile.BadZipFile, rarfile.BadRarFile) as e:
            # Handle specific archive format errors
            if os.path.exists(destination_dir):
                try:
                    shutil.rmtree(destination_dir)
                except Exception as cleanup_e:
                    signals.log.emit(f"Failed to clean up failed install directory: {destination_dir}. Error: {cleanup_e}", is_error=True)
            raise Exception(f"Installation failed: Archive format error (is the file a valid {archive_format.upper()}?). Details: {e}")

        except Exception as e:
            # Handle general errors (network, file system, metadata errors)
            if os.path.exists(destination_dir):
                try:
                    shutil.rmtree(destination_dir)
                except Exception as cleanup_e:
                    signals.log.emit(f"Failed to clean up failed install directory: {destination_dir}. Error: {cleanup_e}", is_error=True)
            raise Exception(f"Installation failed: {e}")

        finally:
            # Clean up the downloaded archive file if it still exists
            if temp_archive_path and os.path.exists(temp_archive_path):
                os.remove(temp_archive_path)


    def _handle_install_success(self, plugin_id):
        """Updates UI after successful installation."""
        self.progress_bar.setVisible(False)
        self.progress_bar.setValue(0)
        self.set_ui_busy(False, f"Plugin '{plugin_id}' installed/updated.")
        
        self.installed_plugins[plugin_id] = True
        self.check_local_plugins() # Re-scan local folder
        self._handle_refresh_success(self.plugin_data) # Re-draw remote list items with updated status

    # --- Launching & Uninstalling ---
    
    def launch_selected_plugin(self, from_launch_tab=False):
        if from_launch_tab:
            selected_item = self.installed_plugin_list.currentItem()
        else:
            selected_item = self.plugin_list.currentItem()
        
        if not selected_item:
            self.log_message("Please select a plugin to launch.")
            return

        plugin_id = selected_item.data(Qt.ItemDataRole.UserRole)
        metadata = self.plugin_data.get(plugin_id, {})

        plugin_folder = os.path.join(self.config['plugins_dir'], plugin_id)

        if not os.path.exists(plugin_folder):
            self.log_message(f"Plugin folder not found: {plugin_folder}")
            return

    # Determine main script: check metadata first, fallback to local
        main_script = metadata.get('main_script')
        if main_script:
            script_path = os.path.join(plugin_folder, main_script)
        else:
        # Auto-detect first .exe or .py in folder
            candidates = [f for f in os.listdir(plugin_folder) if f.endswith(('.exe', '.py'))]
            if not candidates:
                self.log_message(f"No executable or Python script found in plugin '{plugin_id}' folder.")
                return
            script_path = os.path.join(plugin_folder, candidates[0])

        if not os.path.exists(script_path):
            self.log_message(f"Main script not found at: {script_path}")
            return

        try:
            if script_path.endswith('.exe'):
                subprocess.Popen([script_path], close_fds=True)
            elif script_path.endswith('.py'):
                subprocess.Popen([sys.executable, script_path], close_fds=True)
            else:
                os.startfile(script_path)
            self.log_message(f"Successfully launched plugin '{plugin_id}'.")
        except Exception as e:
            self.log_message(f"Failed to launch plugin '{plugin_id}': {e}", is_error=True)

    def uninstall_selected_plugin(self):
        """Removes the selected plugin directory."""
        selected_item = self.installed_plugin_list.currentItem()
        if not selected_item:
            self.log_message("Please select an installed plugin to uninstall.")
            return
            
        plugin_id = selected_item.data(Qt.ItemDataRole.UserRole)
        plugin_name = self.plugin_data.get(plugin_id, {}).get('name', plugin_id)
        
        reply = QMessageBox.question(self, 'Confirm Uninstall',
            f"Are you sure you want to uninstall '{plugin_name}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, 
            QMessageBox.StandardButton.No)

        if reply == QMessageBox.StandardButton.Yes:
            dir_path = os.path.join(self.config['plugins_dir'], plugin_id)
            try:
                if os.path.exists(dir_path):
                    shutil.rmtree(dir_path)
                    del self.installed_plugins[plugin_id]
                    self.log_message(f"🗑️ Successfully uninstalled: {plugin_name}")
                    
                    # Refresh both lists
                    self.check_local_plugins() # Updates internal state and calls _update_installed_list_ui()
                    self._handle_refresh_success(self.plugin_data) # Re-draw remote list items with updated status
                else:
                    self.log_message(f"Error: Directory for '{plugin_id}' not found.", is_error=True)
            except Exception as e:
                self.log_message(f"❌ Failed to uninstall '{plugin_name}': {e}", is_error=True)


    # --- General Utility & Diagnostics ---
    
    def log_message(self, message, is_error=False, to_log=False):
        """Appends a timestamped message to the log area and optionally updates the status bar."""
        timestamp = QDateTime.currentDateTime().toString("HH:mm:ss")
        log_line = f"[{timestamp}] {message}"
        
        if is_error:
            # Use HTML for rich formatting in QTextEdit
            log_line_html = f"<span style='color: #e74c3c;'>{log_line}</span>" 
            self.log_area.append(log_line_html)
        else:
            self.log_area.append(log_line)
        
        if not to_log: 
            self.status_label.setText(message.split('\n')[0]) 

    def update_progress(self, value, status_text=""):
        """Updates the progress bar and status text."""
        self.progress_bar.setValue(value)
        if status_text:
            self.status_label.setText(f"Progress: {status_text}")
            
    def _handle_error(self, error_message):
        """Handles errors emitted by the Worker thread."""
        self.log_message(f"❌ Operation Failed: {error_message}", is_error=True)
        self.set_ui_busy(False, "Operation failed. Check log for details.")
        self.progress_bar.setVisible(False)
        self.progress_bar.setValue(0)
        
    def _handle_log_from_worker(self, message):
        """Handles log messages emitted by the Worker thread."""
        self.log_message(f"Worker Log: {message}", to_log=True)


    def _run_startup_diagnostics(self):
        """Checks for essential dependencies and environment issues."""
        self.log_message(f"--- Startup Diagnostics ---", to_log=True)
        if rarfile is None:
            self.log_message("⚠️ Dependency Warning: 'rarfile' is missing. RAR archives cannot be installed.", is_error=True)
        self.log_message(f"Configuration loaded: Plugins Dir='{self.config['plugins_dir']}'", to_log=True)
        self.log_message(f"Max Worker Threads: {self.threadpool.maxThreadCount()}", to_log=True)


    def set_ui_busy(self, is_busy, status_text=""):
        """
        Sets the UI state to busy or ready. (This method was completed)
        """
        # Controls on Manager Tab
        self.refresh_btn.setEnabled(not is_busy)
        self.install_btn.setEnabled(not is_busy)
        self.manager_launch_btn.setEnabled(not is_busy)
        self.plugin_list.setEnabled(not is_busy)

        # Controls on Launch Tab
        self.launch_only_btn.setEnabled(not is_busy)
        self.uninstall_btn.setEnabled(not is_busy)
        self.installed_plugin_list.setEnabled(not is_busy)
        
        # Settings Tab
        self.json_url_input.setEnabled(not is_busy)
        self.plugins_dir_input.setEnabled(not is_busy)
        self.save_config_btn.setEnabled(not is_busy)

        # Status Update
        if status_text:
            self.status_label.setText(status_text)

        if not is_busy:
            # Re-run button logic when transitioning from busy to not busy
            self.update_manager_buttons()
            self.update_launch_buttons()
            
        QCoreApplication.processEvents() # Ensure UI updates immediately

if __name__ == "__main__":
    app = QApplication(sys.argv)
    manager = PluginManagerApp()
    manager.show()
    # It's good practice to call app.exec() or app.exec_() for PySide/PyQt applications
    sys.exit(app.exec())
