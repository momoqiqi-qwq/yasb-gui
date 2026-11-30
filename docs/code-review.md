# 代码审查与重构记录（application.py 为主）

本次审查覆盖 `app/` 全部 Python 源码，重点是三个体量最大的文件：`app/core/application.py`（1075 行）、`app/pages/widgets.py`（1115 行）、`app/pages/app_settings.py`（1086 行）。下面按「问题 → 原因 → 建议」列出，并标注是否已在本次提交中落地。

## 一、已修复

| 位置 | 问题 | 原因 | 处理 |
|---|---|---|---|
| `app/core/application.py:601` | `FindWindowW(None, self._window.title)` 按窗口标题查找 HWND | `update_nav_labels` 会改写窗口标题，切换语言后按标题查找失败，最小尺寸逻辑静默失效 | 新增 `self._hwnd` 缓存（:158 初始化、:604 回填），只在首次解析 |
| `app/core/application.py:_save_config` | `manager.save_config(approved=approved) if approved else manager.save_config()` | 三元表达式两个分支等价，`approved` 为假时两次调用完全一样，是空转 | 直接透传 `approved` |
| `app/core/application.py` | `self._saving = False` + `self._save_button.is_enabled = True` 在 `_save_config` 内重复出现 5 次 | 异步回调、异常分支各自手写复位，容易漏一处导致保存按钮永久禁用 | 抽出 `_begin_saving`（:946）/ `_end_saving`（:951），全部改调 |
| `app/core/application.py` | `mark_unsaved` / `mark_saved` 结尾三行重复 | 两处都重算 `_unsaved_changes` 并刷新 InfoBar | 抽出 `_sync_save_state`（:941） |
| `app/core/application.py:_show_external_conflict` | 用 `type("Selection", (), {"selected_item": ...})()` 造匿名对象冒充事件参数 | 匿名类型无 IDE 提示、字段重命名即崩，且绕过 `_is_loading` 语义 | 新增 `_refresh_current_page`（:740）直接按当前选中项重渲染 |
| `app/core/application.py:_update_save_button_style` | 给一个 bool 赋值却套了 `try/except` 并写 error 日志 | 该属性赋值不会抛异常，异常分支只会污染日志 | 只保留 `None` 早退 + 直接赋值 |
| `app/core/application.py:1011` | `ofn.lpstrTitle = "Export Config"` 硬编码英文 | 其余界面文案全部走 `t()`，此处漏网，非英文环境显示英文 | 改为 `t("export_config_title")`，并在四个 locale 增键 |
| `app/core/application.py:1002,1010` | 文件名缓冲区长度 260 出现两次魔数 | Win32 MAX_PATH 语义不直观 | 提取 `_FILENAME_BUFFER_SIZE`（:100） |
| `app/core/application.py` | `_on_nav_selection_changed` 每次调用重建 8 项 routes 字典 | 导航是高频路径，每次切页都重建绑定方法字典 | 首次构建后缓存到 `self._nav_routes` |
| `app/core/application.py` | `_on_nav_item_invoked` 每次点击重建 `{"backup": ...}` | 同上 | 移到 `self._footer_actions` |
| `app/core/application.py:_cache_nav_items` | `menu_items` 与 `footer_menu_items` 两段循环逐字重复 | 只差集合属性 | 合并为一个参数化循环 |
| `app/core/application.py:_get_tag` | 裸 `except:` | 会吞掉 `KeyboardInterrupt` / `SystemExit` | 收窄为 `except Exception` |
| `app/core/application.py` | 多处函数内 `import`（`ui.motion`、`core.yasb_schema`、`core.button_defaults`、`Path`、`dump_mapping`、`unified_diff`、`ScrollViewer`、`TextBox`、`ContentDialogButton`） | 启动与交互路径上重复走 import 机制，且让依赖关系不可见 | 全部提到模块顶层，按 isort 排序 |

**验证**：`python -m compileall -q app` 通过；`ruff check app` 通过（含自动修复 `app/core/github_backup.py` 的 import 排序）；`pytest` 566 passed / 1 skipped（跳过 3 个需要真实 WinUI 窗口的 `tests/native_*.py`）。

## 二、建议但未落地

### 性能

1. **`app/pages/widgets.py:512`** —— `_create_widget_item` 对列表中的**每一行**执行 `XamlReader.load(load_xaml("components/WidgetItemRow.xaml")).format(...)`。一个 bar 上有 N 个 widget 就有 N 次 XAML 解析。建议把模板字符串在模块级缓存（`_format` 之前的部分），或先解析一次再克隆。这是该页最大的性能点。
2. **`app/pages/widgets.py:203`** —— `_create_icon` 每次拼 XAML 造 `FontIcon`，而 glyph 全是常量（`&#xE710;` 等）。可按 glyph 做缓存复用。
3. **`app/pages/widgets.py:80`** —— `get_widget_registry()` 每次都跑 `make_defaults(node)` 穿过全部 schema，而 `:105` 与 `:120` 各调一次。建议按 schema 版本缓存结果。
4. **`app/pages/widgets.py`** —— `_widget_search_text` 对每一行都调 `self._config_manager.get_widget(name)`；`_apply_filter` 每轮重建 `total` 集合。可在配置变更时一次性建立 `name -> search_text` 索引。
5. **`app/core/application.py:273-279`** —— 启动用 `DispatcherTimer` 以 50 ms 轮询 `self._config_loaded`，并额外等待满 1.0 秒才收起 spinner（`elapsed = time.time() - self._loading_start_time`）。建议改成配置加载线程完成时用 `dispatcher_queue.try_enqueue` 回调，去掉人为延迟。

### 正确性 / 健壮性

6. **`app/pages/app_settings.py:81-92`** —— `hdc = user32.GetDC(0)` 之后若 `EnumFontFamiliesExW`（:90）抛异常，`ReleaseDC`（:92）不会执行，GDI 句柄泄漏。必须用 `try/finally` 包住。
7. **`app/core/application.py:800,848,894`** —— 三处内联拼接 `ContentDialog` 的 XAML 字符串，而 `:983` 走的是 `dialogs/UnsavedChangesDialog.xaml` 模板。同一个仓库两种做法。建议统一到模板文件或一个 `_show_message_dialog(title_key, message)` 助手。
8. **`app/core/application.py` `_set_min_window_size`** —— 每次调用都重设 `GetWindowLongPtrW` / `SetWindowLongPtrW` / `CallWindowProcW` 的 `restype` / `argtypes`。应在 `_configure_user32()` 里设一次。
9. **`app/core/application.py` `_add_update_badge`** —— 遍历 `footer_menu_items` 只为找 `tag == "app_settings"` 后 break。既然 `_nav_items` 已经以翻译键为索引，可直接 `self._nav_items.get("nav_settings")`。

### 可读性 / 结构

10. **`app/core/application.py` `_apply_theme` 与 `apply_editor_theme`** —— 二者都是 `if/elif` 链把字符串映射到枚举。改成模块级 dict 更短，也更容易补新主题。
11. **`app/core/application.py` `_apply_saved_settings`** —— `mica` 与 `mica_alt` 两个分支各自构造 `MicaBackdrop()`，只差 `MicaKind.BASE` / `BASE_ALT`。
12. **`app/core/application.py` `update_nav_labels`** —— 每次调用都为每个导航项新建 `TextBlock`。语言切换不频繁，可接受；但若要做即时切换，改为更新已有 TextBlock 的 `text` 更省。
13. **`app/core/application.py` `apply_editor_font` / `apply_editor_font_size`** —— 两个方法结构完全同型（先 `_styles_webview` 走 `execute_script_async`，否则退回 legacy TextBox 属性）。可合并成一个接受属性名与值的助手。
14. **`app/pages/app_settings.py:748,767,838`** —— 三处 "遍历 combo 找当前值并设 `selected_index`" 的同样写法（language / theme / backdrop）。可抽 `_select_by_value(combo, values, current)`。
15. **`app/pages/app_settings.py`** —— `copyright_text` 里的作者名、`header_title.text = "YASB GUI"` 为硬编码；而链接的**显示文本**用常量、**点击 URL** 用字面量，形成两份真源。建议统一到 `core/constants.py`。

### 工程配置

16. **`pyproject.toml`** —— `[tool.ruff.lint] select = ["I", "F"]` 只启用了 isort 与 pyflakes。B（bugbear）、SIM、RET、TRY、PERF、UP 全未启用，这正是本次多数问题能长期存在的原因。建议分批启用：先 `B` 与 `SIM`，修完再上 `RET` / `TRY`。

## 三、说明

- 未改动任何界面布局、配色或交互流程；本次提交只涉及逻辑等价重构、重复消除、国际化补齐与静态检查修复。
- `tests/test_editing_experience.py` 的 harness 原本只绑定 `mark_saved`，抽出 `_begin_saving` / `_end_saving` / `_sync_save_state` 后同步绑定了这三个方法，属于测试侧适配，不改变断言语义。
