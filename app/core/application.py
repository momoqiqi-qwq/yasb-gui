"""
YASB GUI - Main Application Module.

Central application class handling window setup, navigation, and routing.
"""

import ctypes
import json
import threading
import time
from ctypes import POINTER, WINFUNCTYPE, c_int, c_void_p, cast, wintypes
from datetime import datetime, timedelta
from pathlib import Path
from typing import Tuple, Union

from core.advanced_config import dump_mapping
from core.button_defaults import ensure_button_css
from core.config_manager import ConfigManager
from core.constants import APP_ICON, IS_EXECUTABLE, LOG_PATH
from core.file_history import unified_diff
from core.localization import t
from core.logger import error, warning
from core.preferences import editor_options, get_preferences
from core.schema_fetcher import is_database_valid
from core.updater import app_updater, updater
from core.win32_types import GWL_WNDPROC, MINMAXINFO, OFN_EXPLORER, OFN_OVERWRITEPROMPT, OPENFILENAMEW, WM_GETMINMAXINFO
from core.yasb_schema import compatibility_errors
from pages.app_settings import AppSettingsPage
from pages.bars import BarsPage
from pages.community import CommunityPage
from pages.env_variables import EnvVariablesPage
from pages.global_settings import GlobalSettingsPage
from pages.history import HistoryPage
from pages.styles import StylesPage
from pages.widgets import WidgetsPage
from typing_extensions import override
from ui.controls import UIFactory
from ui.loader import load_xaml
from ui.motion import PageMotion, instrument_button
from winrt.system import Array
from winrt.windows.foundation import AsyncStatus, IPropertyValue
from winrt.windows.ui.xaml.interop import TypeKind, TypeName
from winui3.microsoft.ui.composition.systembackdrops import MicaKind
from winui3.microsoft.ui.windowing import TitleBarTheme
from winui3.microsoft.ui.xaml import (
    Application,
    DispatcherTimer,
    ElementTheme,
    FrameworkElement,
    LaunchActivatedEventArgs,
    Visibility,
    Window,
)
from winui3.microsoft.ui.xaml.controls import (
    Button,
    ContentControl,
    ContentDialog,
    ContentDialogButton,
    InfoBadge,
    InfoBar,
    NavigationView,
    NavigationViewItem,
    NavigationViewSelectionChangedEventArgs,
    ProgressBar,
    ProgressRing,
    ScrollViewer,
    TextBlock,
    TextBox,
    XamlControlsResources,
)
from winui3.microsoft.ui.xaml.markup import (
    IXamlMetadataProvider,
    IXamlType,
    XamlReader,
    XmlnsDefinition,
)
from winui3.microsoft.ui.xaml.media import DesktopAcrylicBackdrop, FontFamily, MicaBackdrop
from winui3.microsoft.ui.xaml.xamltypeinfo import XamlControlsXamlMetaDataProvider

# NavigationViewItem tag -> localization key, so nav labels can be re-translated.
_NAV_TAG_TO_TRANSLATION = {
    "global": "nav_global",
    "bars": "nav_bars",
    "widgets": "nav_widgets",
    "styles": "nav_styles",
    "environment": "nav_environment",
    "history": "history_title",
    "community": "community_manager_title",
    "backup": "nav_backup",
    "app_settings": "nav_settings",
}

# Saved theme name -> (content theme, title bar theme).
_THEME_MAP = {
    "light": (ElementTheme.LIGHT, TitleBarTheme.LIGHT),
    "dark": (ElementTheme.DARK, TitleBarTheme.DARK),
}

# Size of the OPENFILENAMEW filename buffer (MAX_PATH).
_FILENAME_BUFFER_SIZE = 260

_WNDPROC = WINFUNCTYPE(
    ctypes.c_longlong,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)

_USER32 = None


def _configure_user32():
    """Return user32 with the prototypes the window hook relies on, set up once."""
    global _USER32
    if _USER32 is None:
        user32 = ctypes.windll.user32
        user32.GetWindowLongPtrW.restype = c_void_p
        user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, c_int]
        user32.SetWindowLongPtrW.restype = c_void_p
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, c_int, c_void_p]
        user32.CallWindowProcW.restype = ctypes.c_longlong
        user32.CallWindowProcW.argtypes = [
            c_void_p,
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        _USER32 = user32
    return _USER32


class ConfiguratorApp(Application, IXamlMetadataProvider):
    """Main application class for YASB GUI."""

    def __init__(self):
        super().__init__()
        self._provider = XamlControlsXamlMetaDataProvider()
        self._config_manager = ConfigManager()
        self._window = None
        self._nav_view = None
        self._content_area = None
        self._unsaved_changes = False
        self._unsaved_styles = False  # Track if styles changed
        self._unsaved_config = False  # Track if config changed
        self._styles_editor = None  # Legacy TextBox reference (deprecated)
        self._styles_webview = None  # Monaco editor WebView2 reference
        self._current_bar_name = None
        self._current_widget_name = None
        self._widgets_selected_bar = None
        self._loading = False
        self._nav_items = {}  # Store nav items by tag for updating labels
        self._unsaved_infobar = None  # InfoBar for unsaved changes
        self._config_load_error = None
        self._saving = False
        self._navigation_motion = None
        self._hwnd = None  # Cached top-level window handle for Win32 interop
        self._nav_routes = None  # tag -> page handler, built on first navigation
        self._footer_actions = {"backup": self._backup_config}  # tag -> footer action

        # App update state
        self._update_available = False
        self._update_badge_added = False

        # Page handlers
        self._global_page = GlobalSettingsPage(self)
        self._bars_page = BarsPage(self)
        self._widgets_page = WidgetsPage(self)
        self._styles_page = StylesPage(self)
        self._env_page = EnvVariablesPage(self)
        self._history_page = HistoryPage(self)
        self._community_page = CommunityPage(self)
        self._app_settings_page = AppSettingsPage(self)
        from core.github_backup import get_github_backup_service

        self._github_backup = get_github_backup_service(self._config_manager)

    @override
    def _on_launched(self, args: LaunchActivatedEventArgs):
        """Handle application launch."""
        self._loading_start_time = time.time()

        resources = XamlControlsResources()
        self.resources.merged_dictionaries.append(resources)

        # Flag to prevent navigation during loading
        self._is_loading = True

        self._window = XamlReader.load(load_xaml("MainWindow.xaml")).as_(Window)
        self._window.title = t("app_title")
        self._window.extends_content_into_title_bar = True

        # Set window icon
        self._set_window_icon()

        # Apply saved appearance settings
        self._apply_saved_settings()

        self._nav_view = self._window.content.as_(NavigationView)
        self._content_area = self._nav_view.find_name("ContentArea").as_(ContentControl)
        self._loading_spinner = self._nav_view.find_name("LoadingSpinner")
        self._nav_view.add_selection_changed(self._on_nav_selection_changed)
        self._nav_view.add_item_invoked(self._on_nav_item_invoked)

        # Setup unsaved changes footer
        self._setup_unsaved_footer()

        # Store nav items and apply translations
        self._cache_nav_items()
        self.update_nav_labels()

        # Add window close handler
        self._window.add_closed(self._on_window_closed)

        # Register loaded handler BEFORE activate
        self._nav_view.add_loaded(self._on_nav_view_loaded)

        # Show window immediately with spinner
        self._window.activate()

        # Set minimum window size
        self._set_min_window_size(960, 720)

    def get_element_theme(self):
        """Get the current element theme based on app preferences."""
        prefs = get_preferences()
        theme_setting = prefs.get("theme", "default") if prefs else "default"

        if theme_setting == "light":
            return ElementTheme.LIGHT
        elif theme_setting == "dark":
            return ElementTheme.DARK
        else:
            return ElementTheme.DEFAULT

    def create_dialog(self, xaml_content: str) -> ContentDialog:
        """Create a ContentDialog with proper root and theme settings.

        Args:
            xaml_content: The XAML string content for the dialog

        Returns:
            The configured ContentDialog instance
        """
        dialog = XamlReader.load(xaml_content).as_(ContentDialog)
        dialog.xaml_root = self._window.content.xaml_root
        dialog.requested_theme = self.get_element_theme()
        return dialog

    def _on_nav_view_loaded(self, sender, args):
        """Handle NavigationView loaded - check config and load if valid."""
        # First check if YASB config files exist
        is_valid, missing = self._config_manager.is_config_valid()
        if not is_valid:
            self._show_missing_config_dialog(missing)
            return

        def load_in_background():
            try:
                self._config_manager.load_config()
            except Exception as e:
                self._config_load_error = str(e)
                error(f"Failed to load config: {e}", exc_info=True)
            finally:
                self._config_loaded = True

        self._config_loaded = False
        self._schema_check_done = False
        threading.Thread(target=load_in_background, daemon=True).start()

        # Start a timer to check when loading is complete
        self._load_check_timer = DispatcherTimer()
        self._load_check_timer.interval = timedelta(milliseconds=50)

        def check_loaded(s, e):
            if self._config_loaded:
                # Ensure minimum 1 second spinner time
                elapsed = time.time() - self._loading_start_time
                if elapsed >= 1.0:
                    self._load_check_timer.stop()
                    if self._config_load_error:
                        self._show_config_error_dialog(self._config_load_error)
                        return
                    # Check schema database before showing content
                    self._check_schema_database()

        self._load_check_timer.add_tick(check_loaded)
        self._load_check_timer.start()

    def _show_missing_config_dialog(self, missing: str):
        """Show dialog when YASB config files are missing."""
        # Hide spinner
        spinner = self._loading_spinner.as_(ProgressRing)
        spinner.is_active = False
        spinner.visibility = Visibility.COLLAPSED

        template = load_xaml("dialogs/MissingConfigDialog.xaml")
        dialog_xaml = template.format(
            title=UIFactory.escape_xml(t("missing_config_title")),
            message=UIFactory.escape_xml(t("missing_config_message")),
            hint=UIFactory.escape_xml(t("missing_config_hint")),
            primary=UIFactory.escape_xml(t("common_exit")),
        )
        dialog = self.create_dialog(dialog_xaml)

        def on_primary(s, e):
            self._window.close()

        dialog.add_primary_button_click(on_primary)
        dialog.show_async()

    def _show_config_error_dialog(self, error_message: str):
        """Show dialog when config fails to load and exit on close."""
        spinner = self._loading_spinner.as_(ProgressRing)
        spinner.is_active = False
        spinner.visibility = Visibility.COLLAPSED

        template = load_xaml("dialogs/MissingConfigDialog.xaml")
        dialog_xaml = template.format(
            title=UIFactory.escape_xml(t("config_load_error_title")),
            message=UIFactory.escape_xml(t("config_load_error_message").format(error=error_message)),
            hint=UIFactory.escape_xml(t("config_load_error_hint").format(log_path=str(LOG_PATH))),
            primary=UIFactory.escape_xml(t("common_exit")),
        )
        dialog = self.create_dialog(dialog_xaml)

        def on_primary(s, e):
            self._window.close()

        dialog.add_primary_button_click(on_primary)
        dialog.show_async()

    def _check_schema_database(self):
        """Check if schema database exists and is up to date."""
        from core.yasb_schema import widget_schemas

        if widget_schemas():
            self._widgets_page.reload_registry()
            self._show_initial_content()
            if IS_EXECUTABLE:
                self._check_app_updates_background()
            return
        # Check files existence
        if not is_database_valid() or not updater.is_registry_present():
            self._show_schema_dialog(mode="required")
            return

        # Check if app was updated to a new version
        if updater.has_version_changed():
            self._show_schema_dialog(mode="version_updated")
            return

        # Check metadata age
        _, age = updater.get_last_update_info()
        if age >= 7:
            # Database is old - prompt user
            self._show_schema_dialog(mode="outdated", age_days=age)
        else:
            # Database is valid and up to date
            self._show_initial_content()
            # Check for app updates in background after initial content is shown (only for executables)
            if IS_EXECUTABLE:
                self._check_app_updates_background()

    def _show_schema_dialog(self, mode: str = "required", age_days: int = 0, error_msg: str = ""):
        """
        Show unified schema dialog for all states.

        Modes:
            - "required": First start, must download (Update Now / Exit)
            - "version_updated": App version changed, auto-download (no buttons)
            - "outdated": Database old, optional update (Update Now / Later)
            - "failed": Download failed (Retry / Continue Anyway)
        """

        # Determine title, status text, and buttons based on mode
        if mode == "required":
            title = t("schema_download_title")
            status = t("schema_download_required")
            primary = t("common_update_now")
            secondary = t("common_exit")
        elif mode == "version_updated":
            title = t("schema_version_updated_title")
            status = t("schema_version_updated_message")
            primary = t("common_update_now")
            secondary = t("common_later")
        elif mode == "outdated":
            title = t("schema_outdated_title")
            status = t("schema_outdated_message").format(days=age_days)
            primary = t("common_update_now")
            secondary = t("common_later")
        elif mode == "failed":
            title = t("schema_download_failed_title")
            status = f"{t('schema_download_failed_message')}\n\n{error_msg}"
            primary = t("common_retry")
            secondary = t("common_continue_anyway")
        else:
            title = t("schema_update_title")
            status = t("schema_downloading")
            primary = t("common_update_now")
            secondary = t("common_later")

        template = load_xaml("dialogs/SchemaDatabaseUpdateDialog.xaml")
        dialog_xaml = template.format(
            title=UIFactory.escape_xml(title),
            status=UIFactory.escape_xml(status),
            primary=UIFactory.escape_xml(primary),
            secondary=UIFactory.escape_xml(secondary),
        )
        dialog = self.create_dialog(dialog_xaml)

        self._schema_dialog = dialog
        self._schema_status_text = dialog.find_name("StatusText").as_(TextBlock)
        self._schema_progress_bar = dialog.find_name("ProgressBar").as_(ProgressBar)
        self._schema_mode = mode
        self._schema_downloading = False
        self._schema_is_required = mode in ("required", "failed")

        def on_closing(sender, args):
            # Prevent dialog from closing while downloading
            if self._schema_downloading:
                args.cancel = True

        def on_primary(s, e):
            if mode in ("required", "outdated", "version_updated", "failed"):
                # Start download - mark as downloading to prevent close
                self._schema_downloading = True
                self._start_schema_download()

        def on_secondary(s, e):
            if mode == "required":
                # Exit app
                self._window.close()
            elif mode in ("outdated", "version_updated"):
                # Skip update
                self._show_initial_content()
            elif mode == "failed":
                # Continue anyway
                self._show_initial_content()

        dialog.add_closing(on_closing)
        dialog.add_primary_button_click(on_primary)
        dialog.add_secondary_button_click(on_secondary)
        dialog.show_async()

    def _start_schema_download(self):
        """Start downloading schemas, updating the current dialog."""
        # Disable buttons and show progress bar
        self._schema_progress_bar.visibility = Visibility.VISIBLE
        self._schema_dialog.is_primary_button_enabled = False
        self._schema_dialog.is_secondary_button_enabled = False

        def download_schemas():
            def progress_callback(current, total, message):
                def update_ui():
                    self._schema_progress_bar.value = (current / total) * 100

                self._window.dispatcher_queue.try_enqueue(update_ui)

            success, message = updater.update_sync(progress_callback)

            def on_complete():
                # Allow dialog to close now
                self._schema_downloading = False
                self._schema_dialog.hide()

                if success:
                    # Reload registry in widgets page as it might have been missing/empty
                    self._widgets_page.reload_registry()
                    self._show_initial_content()
                elif self._schema_is_required:
                    # Failed but required - show error dialog
                    self._window.dispatcher_queue.try_enqueue(
                        lambda: self._show_schema_dialog(mode="failed", error_msg=message)
                    )
                else:
                    # Failed optional - just continue
                    self._show_initial_content()

            self._window.dispatcher_queue.try_enqueue(on_complete)

        threading.Thread(target=download_schemas, daemon=True).start()

    def _show_initial_content(self):
        """Show the initial content after loading is complete."""
        # Hide spinner
        spinner = self._loading_spinner.as_(ProgressRing)
        spinner.is_active = False
        spinner.visibility = Visibility.COLLAPSED

        # Show content area
        self._content_area.visibility = Visibility.VISIBLE

        # Loading complete - allow navigation
        self._is_loading = False

        # Select first item - this triggers _on_nav_selection_changed which shows the page
        initial = get_preferences().get("startup_page", "global")
        initial_key = {
            "app_settings": "nav_settings",
            "history": "history_title",
            "community": "community_manager_title",
        }.get(initial, "nav_" + initial)
        item = self._nav_items.get(initial_key)
        if item is not None:
            self._nav_view.selected_item = item
        elif self._nav_view.menu_items.size > 0:
            self._nav_view.selected_item = self._nav_view.menu_items.get_at(0)

    def _check_app_updates_background(self):
        """Check for app updates in background (non-blocking)."""
        app_updater.start_background_check(self._on_update_found)

    def _on_update_found(self):
        """Callback when update is found - must run on UI thread."""
        self._update_available = True
        self._window.dispatcher_queue.try_enqueue(self._add_update_badge)

    def _add_update_badge(self):
        """Add update badge to Settings navigation item."""
        if self._update_badge_added:
            return

        try:
            # Find the settings navigation item (in footer)
            for i in range(self._nav_view.footer_menu_items.size):
                item = self._nav_view.footer_menu_items.get_at(i).as_(NavigationViewItem)
                if item:
                    tag = self._get_tag(item)

                    if tag == "app_settings":
                        # Create InfoBadge with count
                        badge = InfoBadge()
                        badge.value = 1
                        item.info_badge = badge

                        self._update_badge_added = True
                        break
        except Exception as e:
            error(f"Failed to add update badge: {e}")

    def has_app_update(self) -> bool:
        """Check if app update is available."""
        return self._update_available

    def _setup_unsaved_footer(self):
        """Setup the unsaved changes InfoBar."""
        self._unsaved_infobar = self._nav_view.find_name("UnsavedInfoBar").as_(InfoBar)
        save_btn = self._nav_view.find_name("SaveButton").as_(Button)
        self._save_button = save_btn
        later_btn = self._nav_view.find_name("LaterButton").as_(Button)

        instrument_button(save_btn)
        instrument_button(later_btn)

        # Set translated title
        self._unsaved_infobar.title = t("unsaved_footer")

        # Set button content via TextBlock (WinUI3 requirement)
        save_btn.content = UIFactory.create_text_block(t("unsaved_save"), margin="0")
        later_btn.content = UIFactory.create_text_block(t("unsaved_discard"), margin="0")

        # Add click handlers
        save_btn.add_click(lambda s, e: self._save_and_hide_footer())
        later_btn.add_click(lambda s, e: self._discard_and_hide_footer())

    def _save_and_hide_footer(self):
        """Save config and hide footer."""
        self._save_config()

    def _discard_and_hide_footer(self):
        """Hide footer without discarding - user will save later."""
        self._unsaved_infobar.is_open = False

    def _apply_saved_settings(self):
        """Apply saved theme and backdrop settings on startup."""
        prefs = get_preferences()

        theme = prefs.get("theme", "default")
        self._apply_theme(theme)

        backdrop = prefs.get("backdrop", "mica")
        if backdrop == "mica":
            mica = MicaBackdrop()
            mica.kind = MicaKind.BASE
            self._window.system_backdrop = mica
        elif backdrop == "mica_alt":
            mica = MicaBackdrop()
            mica.kind = MicaKind.BASE_ALT
            self._window.system_backdrop = mica
        elif backdrop == "acrylic":
            self._window.system_backdrop = DesktopAcrylicBackdrop()
        else:
            self._window.system_backdrop = None

    def _set_min_window_size(self, min_width: int, min_height: int):
        """Set minimum window size using WM_GETMINMAXINFO."""
        user32 = _configure_user32()
        # Resolve the handle once: the window title changes when the UI language does.
        hwnd = self._hwnd or user32.FindWindowW(None, self._window.title)
        if not hwnd:
            return
        self._hwnd = hwnd

        # Get DPI scale
        scale = user32.GetDpiForWindow(hwnd) / 96.0
        self._min_w = int(min_width * scale)
        self._min_h = int(min_height * scale)

        orig_proc = user32.GetWindowLongPtrW(hwnd, GWL_WNDPROC)

        def wnd_proc(h, msg, wp, lp):
            if msg == WM_GETMINMAXINFO:
                info = cast(lp, POINTER(MINMAXINFO)).contents
                info.ptMinTrackSize.x = self._min_w
                info.ptMinTrackSize.y = self._min_h
            return user32.CallWindowProcW(orig_proc, h, msg, wp, lp)

        self._wnd_proc = _WNDPROC(wnd_proc)  # prevent GC
        user32.SetWindowLongPtrW(hwnd, GWL_WNDPROC, cast(self._wnd_proc, c_void_p))

    def _set_window_icon(self):
        try:
            self._window.app_window.set_icon(str(APP_ICON))
        except Exception as e:
            warning(f"Failed to set window icon: {e}")

    def _apply_theme(self, theme):
        """Apply theme to the application and title bar."""
        root = self._window.content.as_(FrameworkElement)
        title_bar = self._window.app_window.title_bar

        element_theme, title_bar_theme = _THEME_MAP.get(
            theme, (ElementTheme.DEFAULT, TitleBarTheme.USE_DEFAULT_APP_MODE)
        )
        root.requested_theme = element_theme
        title_bar.preferred_theme = title_bar_theme

    def _cache_nav_items(self):
        """Cache navigation items by their tag for later updates."""
        self._cache_nav_items_in(self._nav_view.menu_items)
        self._cache_nav_items_in(self._nav_view.footer_menu_items)

    def _cache_nav_items_in(self, items):
        """Cache the NavigationViewItems of one item collection by translated key."""
        for i in range(items.size):
            try:
                item = items.get_at(i).as_(NavigationViewItem)
                tag = self._get_tag(item)
                if tag and tag in _NAV_TAG_TO_TRANSLATION:
                    self._nav_items[_NAV_TAG_TO_TRANSLATION[tag]] = item
            except Exception:
                pass  # Separators and non-item entries have no tag

    def update_nav_labels(self):
        """Update navigation labels with current language translations."""
        for translation_key, nav_item in self._nav_items.items():
            try:
                translated = t(translation_key)
                # Create a TextBlock with the translated text
                nav_item.content = UIFactory.create_text_block(translated, margin="0")
            except Exception as e:
                error(f"Error updating nav label {translation_key}: {e}")

        # Update window title too
        if self._window:
            self._window.title = t("app_title")

    def _get_tag(self, nav_item):
        """Extract tag string from navigation item."""
        try:
            # Cast to NavigationViewItem if needed
            if hasattr(nav_item, "as_"):
                nav_item = nav_item.as_(NavigationViewItem)
            tag_obj = nav_item.tag
            if tag_obj is None:
                return None
            return tag_obj.as_(IPropertyValue).get_string()
        except Exception:
            return None

    def _on_nav_selection_changed(self, sender, args: NavigationViewSelectionChangedEventArgs):
        """Handle navigation selection changes."""
        # Skip navigation while still loading
        if self._is_loading:
            return

        try:
            selected = args.selected_item
            if not selected:
                return

            nav_item = selected.as_(NavigationViewItem)
            tag = self._get_tag(nav_item)
            if not tag:
                return

            if self._nav_routes is None:
                self._nav_routes = {
                    "global": self._global_page.show,
                    "bars": self._bars_page.show,
                    "widgets": self._widgets_page.show,
                    "styles": self._styles_page.show,
                    "environment": self._env_page.show,
                    "app_settings": self._app_settings_page.show,
                    "history": self._history_page.show,
                    "community": self._community_page.show,
                }

            handler = self._nav_routes.get(tag)
            if handler:
                previous = self._content_area.content
                handler()
                if self._content_area.content != previous:
                    if self._navigation_motion is None:
                        self._navigation_motion = PageMotion(self._content_area)
                    self._navigation_motion.play()
        except Exception as e:
            error(f"Navigation error: {e}", exc_info=True)

    def _on_nav_item_invoked(self, sender, args):
        """Handle footer button clicks (actions)."""
        try:
            item = args.invoked_item_container
            if not item:
                return

            nav_item = item.as_(NavigationViewItem)
            tag = self._get_tag(nav_item)
            if not tag:
                return

            handler = self._footer_actions.get(tag)
            if handler:
                handler()
        except Exception as e:
            error(f"Footer action error: {e}", exc_info=True)

    def _refresh_current_page(self):
        """Re-render the page for the currently selected navigation item."""
        if self._nav_view is None:
            return
        selected = self._nav_view.selected_item
        if not selected:
            return
        tag = self._get_tag(selected.as_(NavigationViewItem))
        handler = (self._nav_routes or {}).get(tag)
        if handler:
            handler()

    def _save_config(self, on_saved=None, approved=None):
        """Save configuration to disk - only saves what has changed."""
        if self._saving:
            return
        manager = self._config_manager
        filenames = (["config.yaml"] if self._unsaved_config else []) + (["styles.css"] if self._unsaved_styles else [])
        if hasattr(manager, "external_changes"):
            try:
                changed = manager.external_changes(filenames)
            except OSError as exc:
                self._show_save_error(str(exc))
                return
            if any(name not in (approved or {}) or approved[name] != version for name, version in changed.items()):
                self._show_external_conflict(on_saved)
                return

        def finish(content=None):
            try:
                if self._unsaved_config and not manager.save_config(approved=approved):
                    raise OSError(t("save_config_failed"))
                if self._unsaved_styles:
                    if not isinstance(content, str):
                        raise ValueError(t("save_editor_not_ready"))
                    if not manager.save_styles(content, approved=approved):
                        raise OSError(t("save_styles_failed"))
                if self._unsaved_config or self._unsaved_styles:
                    github_backup = getattr(self, "_github_backup", None)
                    if github_backup is not None:
                        github_backup.notify_local_save()
                self.mark_saved()
                if on_saved and not self._unsaved_changes:
                    self._saving = False
                    on_saved()
            except Exception as exc:
                error(f"Save error: {exc}", exc_info=True)
                self.mark_saved()  # Recompute each file separately after partial success.
                if getattr(manager, "last_conflict", None):
                    self._show_external_conflict(on_saved)
                else:
                    self._show_save_error(str(exc))
            finally:
                self._end_saving()

        try:
            if self._unsaved_config:
                issues = compatibility_errors(self._config_manager.config)
                if issues:
                    message = UIFactory.escape_xml("\n".join(issues[:10]))
                    dialog = self.create_dialog(
                        '<ContentDialog xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" '
                        f'Title="{UIFactory.escape_xml(t("schema_incompatible"))}" '
                        f'CloseButtonText="{UIFactory.escape_xml(t("common_ok"))}">'
                        f'<TextBlock Text="{message}" TextWrapping="Wrap"/></ContentDialog>'
                    )
                    dialog.show_async()
                    return
            self._begin_saving()
            if self._unsaved_styles and self._styles_webview and self._styles_page._editor_ready:

                def retrieved(op, status):
                    if status == AsyncStatus.COMPLETED:
                        try:
                            content = json.loads(op.get_results())
                        except Exception as exc:
                            self._end_saving()
                            self._show_save_error(str(exc))
                            return
                        finish(content)
                    else:
                        self._end_saving()
                        self._show_save_error(t("save_editor_not_ready"))

                self._styles_webview.execute_script_async("getContent()").completed = retrieved
            else:
                finish(self._styles_page._draft_content)
        except Exception as e:
            self._end_saving()
            error(f"Save error: {e}", exc_info=True)
            self._show_save_error(str(e))

    def _reload_disk_file(self, filename):
        """Reload one file without discarding the other file's unsaved work."""
        if filename == "config.yaml":
            self._config_manager.load_config()
            self._widgets_page.reload_registry()
        else:
            content = self._config_manager.load_styles()
            self._styles_page._draft_content = content
            self._styles_page._pending_content = content
            if self._styles_webview and self._styles_page._editor_ready:
                self._styles_webview.execute_script_async(f"setContent({json.dumps(content)})")
        self.mark_saved()

    def _show_external_conflict(self, on_saved=None):
        filenames = (["config.yaml"] if self._unsaved_config else []) + (["styles.css"] if self._unsaved_styles else [])
        changed = self._config_manager.external_changes(filenames)
        dialog = self.create_dialog(
            '<ContentDialog xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" '
            f'Title="{UIFactory.escape_xml(t("history_conflict_title"))}" '
            f'PrimaryButtonText="{UIFactory.escape_xml(t("history_overwrite"))}" '
            f'SecondaryButtonText="{UIFactory.escape_xml(t("history_reload"))}" '
            f'CloseButtonText="{UIFactory.escape_xml(t("common_cancel"))}" DefaultButton="Close"/>'
        )
        body = UIFactory.create_stack_panel()
        body.children.append(UIFactory.create_text_block(t("history_conflict_hint"), wrap=True))
        differences = []
        for filename in changed:
            path = Path(
                self._config_manager.config_path if filename == "config.yaml" else self._config_manager.styles_path
            )
            before = path.read_text(encoding="utf-8") if path.exists() else ""
            after = (
                dump_mapping(self._config_manager.config)
                if filename == "config.yaml"
                else (self._styles_page._draft_content or "")
            )
            differences.append(unified_diff(before, after, filename + " (disk)", filename + " (GUI)"))
        textbox = TextBox()
        textbox.accepts_return = True
        textbox.is_read_only = True
        textbox.text = "\n\n".join(differences)
        viewer = ScrollViewer()
        viewer.max_height = 320
        viewer.content = textbox
        body.children.append(viewer)
        dialog.content = body

        def closed(sender, args):
            if args.result == ContentDialogButton.PRIMARY:
                self._save_config(on_saved=on_saved, approved=changed)
            elif args.result == ContentDialogButton.SECONDARY:
                try:
                    for filename in changed:
                        self._reload_disk_file(filename)
                    self._refresh_current_page()
                except Exception as exc:
                    self._show_save_error(str(exc))

        dialog.add_closed(closed)
        dialog.show_async()

    def _show_save_error(self, message):
        dialog = self.create_dialog(
            '<ContentDialog xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" '
            f'Title="{UIFactory.escape_xml(t("save_failed"))}" '
            f'CloseButtonText="{UIFactory.escape_xml(t("common_ok"))}">'
            f'<TextBlock Text="{UIFactory.escape_xml(message)}" TextWrapping="Wrap"/></ContentDialog>'
        )
        dialog.show_async()

    def stage_button_styles(self):
        """Keep generated button styles in the same draft and save flow as user CSS."""
        page = self._styles_page
        current = page._draft_content
        if current is None:
            current = self._config_manager.load_styles()
        content = ensure_button_css(current)
        if content == current:
            return
        if page._editor_ready and page._webview:
            page._webview.execute_script_async(f"setFormattedContent({json.dumps(content)})")
        page._draft_content = content
        page._pending_content = content
        self.mark_unsaved("styles", current_styles=content)

    def mark_unsaved(self, change_type="config", current_styles=None):
        """Mark unsaved changes, checking if content actually differs from original.

        Args:
            change_type: "config" for config changes, "styles" for CSS changes
            current_styles: Current CSS content (required for styles comparison)
        """
        if change_type == "styles":
            if current_styles is not None:
                self._unsaved_styles = self._config_manager.has_styles_changed(current_styles)
            else:
                self._unsaved_styles = True
        else:
            self._unsaved_config = self._config_manager.has_config_changed()

        self._sync_save_state()

    def mark_saved(self):
        """Mark that changes have been saved and reset save button style."""
        self._unsaved_config = self._config_manager.has_config_changed()
        draft = self._styles_page._draft_content
        self._unsaved_styles = draft is not None and self._config_manager.has_styles_changed(draft)
        self._sync_save_state()

    def _sync_save_state(self):
        """Recompute the combined dirty flag and refresh the save affordances."""
        self._unsaved_changes = self._unsaved_config or self._unsaved_styles
        self._update_save_button_style()

    def _begin_saving(self):
        """Mark a save as in flight and disable the save button while it runs."""
        self._saving = True
        self._save_button.is_enabled = False

    def _end_saving(self):
        """Clear the in-flight save marker and let the user save again."""
        self._saving = False
        if self._save_button is not None:
            self._save_button.is_enabled = True

    def _update_save_button_style(self):
        """Show or hide the unsaved changes InfoBar."""
        if self._unsaved_infobar is None:
            return
        self._unsaved_infobar.is_open = bool(self._unsaved_changes)

    def _on_window_closed(self, sender, args):
        """Handle window close event - show dialog if unsaved changes."""
        if self._saving:
            args.handled = True
            return
        if self._unsaved_changes:
            # Prevent close and show dialog
            args.handled = True
            self._show_unsaved_dialog()

    def _show_unsaved_dialog(self):
        """Show unsaved changes dialog."""
        template = load_xaml("dialogs/UnsavedChangesDialog.xaml")
        dialog_xaml = template.format(
            title=UIFactory.escape_xml(t("unsaved_title")),
            primary=UIFactory.escape_xml(t("unsaved_save")),
            secondary=UIFactory.escape_xml(t("unsaved_dont_save")),
            close=UIFactory.escape_xml(t("unsaved_cancel")),
            body=UIFactory.escape_xml(t("unsaved_message")),
        )
        dialog = self.create_dialog(dialog_xaml)

        def closed(s, e):
            if e.result == ContentDialogButton.PRIMARY:
                self._save_config(on_saved=self._window.close)
            elif e.result == ContentDialogButton.SECONDARY:
                self._unsaved_changes = False
                self._window.close()

        dialog.add_closed(closed)
        dialog.show_async()

    def apply_editor_options(self):
        if self._styles_webview and self._styles_page._editor_ready:
            self._styles_webview.execute_script_async(f"setEditorOptions({json.dumps(editor_options())})")

    def _backup_config(self):
        """Backup config folder as a zip file."""

        file_buffer = ctypes.create_unicode_buffer(_FILENAME_BUFFER_SIZE)
        file_buffer.value = f"yasb_config_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"

        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        ofn.hwndOwner = ctypes.windll.user32.GetActiveWindow()
        ofn.lpstrFilter = "ZIP Archive (*.zip)\0*.zip\0"
        ofn.lpstrFile = ctypes.cast(file_buffer, wintypes.LPWSTR)
        ofn.nMaxFile = _FILENAME_BUFFER_SIZE
        ofn.lpstrTitle = t("export_config_title")
        ofn.Flags = OFN_EXPLORER | OFN_OVERWRITEPROMPT
        ofn.lpstrDefExt = "zip"

        if ctypes.windll.comdlg32.GetSaveFileNameW(ctypes.byref(ofn)):
            self._config_manager.export_config(file_buffer.value)

    def apply_editor_font(self, font_name):
        """Apply font to all code editors (CSS and YAML)."""
        try:
            # Apply to Monaco styles editor if it exists
            if self._styles_webview:
                js_font = json.dumps(font_name)
                self._styles_webview.execute_script_async(f"setFont({js_font}, null)")
            # Fallback to legacy TextBox
            elif self._styles_editor:
                font_family = FontFamily(font_name)
                self._styles_editor.font_family = font_family
        except Exception as e:
            error(f"Error applying editor font: {e}")

    def apply_editor_font_size(self, font_size):
        """Apply font size to all code editors (CSS and YAML)."""
        try:
            # Apply to Monaco styles editor if it exists
            if self._styles_webview:
                self._styles_webview.execute_script_async(f"setFont(null, {font_size})")
            # Fallback to legacy TextBox
            elif self._styles_editor:
                self._styles_editor.font_size = font_size
        except Exception as e:
            error(f"Error applying editor font size: {e}")

    def apply_editor_theme(self, theme):
        """Apply theme to all code editors (CSS and YAML).

        Args:
            theme: 'auto', 'light', or 'dark'
        """
        try:
            # Determine actual theme if 'auto'
            if theme == "auto":
                prefs = get_preferences()
                app_theme = prefs.get("theme", "default") if prefs else "default"
                if app_theme == "light":
                    actual_theme = "light"
                elif app_theme == "dark":
                    actual_theme = "dark"
                else:
                    # Follow system - default to dark
                    actual_theme = "dark"
            else:
                actual_theme = theme

            # Apply to Monaco styles editor
            if self._styles_webview:
                js_theme = json.dumps(actual_theme)
                self._styles_webview.execute_script_async(f"setTheme({js_theme})")
        except Exception as e:
            error(f"Error applying editor theme: {e}")

    @override
    def get_xaml_type(self, type: Union[TypeName, Tuple[str, TypeKind]]) -> IXamlType:
        return self._provider.get_xaml_type(type)

    @override
    def get_xaml_type_by_full_name(self, full_name: str) -> IXamlType:
        return self._provider.get_xaml_type_by_full_name(full_name)

    @override
    def get_xmlns_definitions(self) -> Array[XmlnsDefinition]:
        return self._provider.get_xmlns_definitions()
