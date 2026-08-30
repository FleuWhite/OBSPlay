# OBSPlay — CLAUDE.md (контекст для новых чатов)

## Что это
Замена NVIDIA ShadowPlay на базе OBS Studio. Python 3.11 + PyQt6, Windows.
Единственное требование к пользователю — установленный OBS 28+; всё остальное
приложение настраивает само.

## Точка входа — одна
`obsplay.py` — единственная точка входа и для исходников, и для PyInstaller.
Второй вход (`overlay.py`) и OBS-скрипт
(`obsplay_settings.py`) удалены 09.08.2026 вместе с UDP-транспортом: две версии
расходились по функциональности и правки проверялись не в том окружении, в
котором работал пользователь.

С 30.08.2026 поддерживается Windows-дистрибутив: PyInstaller onedir + per-user
Inno Setup. В установленной версии ресурсы читаются из `_MEIPASS`, настройки —
только из `%LOCALAPPDATA%\OBSPlay`. Внешний FFmpeg всегда изолирован в
`vendor/bin`: нельзя позволять PyInstaller копировать его DLL в корень
`_internal`, иначе они подменяют DLL Qt Multimedia.

```bash
py -3.11 obsplay.py          # обычный запуск
py -3.11 obsplay.py --setup  # заново прогнать мастер первого запуска
py -3.11 obsplay.py --test   # выстрелить все уведомления для визуальной проверки
.\build.ps1                  # updater-helper + приложение + Inno installer
```
В PATH `python` = 3.14 без PyQt6 — всегда `py -3.11`.

## Дистрибутив и обновления

- Версия и publisher живут только в `core/version.py`; перед сборкой
  `tools/sync_release_metadata.py` генерирует Inno/PE metadata.
- `obsplay.spec` собирает onedir, `updater.spec` — отдельный onefile helper.
  Helper копируется в writable update-dir, ждёт выхода родителя, запускает Inno
  и после успеха стартует новую версию. Нельзя запускать Inno прямо из OBSPlay:
  его `AppMutex` проверяется раньше, чем процесс успевает закрыться.
- Update manifest подписан Ed25519 и дополнительно фиксирует HTTPS URL, размер и
  SHA-256. Закрытый GitHub repo не годится как анонимный feed для друзей; feed
  включается только после появления публичного distribution endpoint.
- Приватный signing key никогда не коммитится. Загрузка его в GitHub Actions
  Secrets требует отдельного явного разрешения владельца.
- Inno перед upgrade очищает только `{app}\_internal` и основной EXE. Данные,
  OBS-профиль, бэкапы и клипы лежат вне `{app}` и uninstall их не удаляет.

## Архитектура связи с OBS (websocket, не UDP)
`core/obs_ws.py` — клиент obs-websocket v5, встроенного в OBS 28+. Один
супервизор-поток владеет сокетом, переподключается сам, events переливаются в
EventBus под именами `obs.*`. Запросы из других потоков сериализуются локом и
коррелируются по requestId.

Первый запуск (`bootstrap.needs_full_setup`) поднимает мастер: он создаёт
отдельный профиль OBS с именем `OBSPlay`, включает websocket и перезапускает OBS.
Существующий профиль пользователя не трогается.

## Структура
```
obsplay.py                  # точка входа, owns lifecycle всех модулей
core/
  obs_ws.py                 # obs-websocket v5 клиент
  bootstrap.py              # первый запуск, provisioning OBS
  obs_setup.py              # запись профиля OBS (качество, fps, длина реплея)
  obs_locator.py            # поиск установленного OBS
  obs_launcher.py           # запуск/перезапуск OBS
  config.py                 # config.json + poll каждые 2 с
  version.py                # единая версия, publisher, update feed/key
  updates.py                # signed feed, download, updater hand-off
  obs_backup.py             # transactional snapshot/restore OBS config
  event_bus.py              # синхронная шина событий
  hotkeys.py                # глобальные хоткеи через RegisterHotKey
  single_instance.py        # именованный мьютекс
  tray.py, paths.py, winapi.py, autostart.py
modules/
  quick_menu/               # оверлей-панель (hotkey ctrl+shift+z)
  gallery/                  # библиотека клипов, плеер, trim/compress
  notifications/            # уведомления в стиле NVIDIA App
  status_indicator/         # точка записи + прогресс экспорта
  smart_folders/            # раскладка записей по папкам игр
  app_audio/                # захват звука активного приложения на свой трек
ui/                         # settings_window, wizard, theme
```

## Thread safety (КРИТИЧНО)
- Websocket и ffmpeg-воркеры живут в фоновых потоках.
- Любой вызов Qt из не-Qt потока маршалуется через `QObject` с `pyqtSignal`
  (паттерн `_Bridge`). `QTimer.singleShot` из чужого потока **не работает**.
- Примеры: `modules/gallery/module.py::_Bridge`, `_EditPanel._sig_*`,
  `_FrameBridge`, `_PosterBridge` в `player.py`.

## Паттерн виджетов
- Виджеты оверлея — **top-level** (без родителя), иначе `setWindowOpacity()` не работает.
- Win32 click-through: `WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`,
  применять после `show()`.
- Позиционирование — по `screen.availableGeometry()` (учитывает taskbar).
- `QPropertyAnimation` и `QParallelAnimationGroup` создавать **без родителя**;
  `.finished` ненадёжен → cleanup вешать на `QTimer.singleShot(dur + 20, fn)`.

## Автозакрытие оверлея (легко сломать)
Панель быстрого меню и панель галереи закрываются по потере фокуса
(`_poll_focus`, `changeEvent`). Чтобы это не срабатывало не вовремя:
- `_companions` — окна, которые держат панель живой, пока сфокусированы;
- `_linked_companions` — закрываются **вместе** с панелью (там лежит плеер:
  инвариант «закрылся оверлей — закрылся плеер»);
- `is_busy()` у компаньона запрещает автозакрытие (идёт экспорт);
- `set_drag_active()` / `set_modal_active()` — пауза автозакрытия на время
  DnD или модального листа внутри оверлея.

## Контракт данных галереи
`scanner.scan()` отдаёт список словарей:
```
path, filename, game, size_bytes, mtime, mtime_dt, pixmap,
duration_s, duration_str,
kind: "video" | "image"     # image — PNG-кадр, сохранённый из плеера
pending: bool               # опционально: плитка файла, который ffmpeg ещё пишет
```
`kind` читать всегда как `v.get("kind", "video")` — синтетическая плитка экспорта
это поле имеет, но сторонний код может собрать словарь без него.
Плитки с `pending` нельзя открывать и перетаскивать.

## thumbnailer — три кэша, не один
- `get_sync(path)` — миниатюра 360 px для плиток. **Никогда** не грузить сюда
  1280 px: 262 клипа × 3,5 МБ = ~1 ГБ RSS, именно на этом приложение и пухло.
- `get_poster(path)` / `request_poster(path, cb)` — кадр 1280 px для плеера,
  генерируется по запросу. `get_poster` блокирующий, в UI звать асинхронную версию.
- `request_scrub_frames(path, count, cb)` — кадры для превью при наведении.
- Длительности лежат в sidecar-кэше (`%TEMP%/obsplay_durations_v1.json`, ключ
  путь+mtime) и подставляются прямо в `scan()`. Без него каждое сканирование
  запускало ffprobe по всей библиотеке.
- Фоновая работа идёт через пул из 2 воркеров и семафор `_SEM`, а не поток на файл.

## Экспорт (trim / compress / кадр)
- Очередь живёт в `_EditPanel` (`_ExportJob`, `_enqueue`, `_start_next`,
  `_cancel_active`, `_cancel_queued`). Второй экспорт встаёт в очередь, а не теряется.
- Выходной путь выбирается в момент старта задания, а не постановки в очередь —
  иначе два одинаковых задания разрешились бы в одно имя.
- Наружу уходят колбэки `_export_start_cb(out, src, dur)`, `*_progress_cb(out, pct)`,
  `*_done_cb(out, ok)`. Прогресс тегируется **выходным** файлом, а не исходником:
  на этом строится плитка нового клипа в галерее (`_pending_export` в `module.py`).
- Отмена = `ok=False` наружу, ffmpeg terminate, недописанный файл удаляется.

## Защита от разрушительных действий
Instant Replay выключается **в два шага** (`_Row.arm_confirm`): первый клик
переводит строку в «Stop the replay buffer?», подтверждение живёт 250 мс мёртвого
времени (гасит дабл-клик), срабатывает по отпусканию, само откатывается по TTL,
по Esc, по клику мимо, по действию в другой строке и при закрытии меню. Кнопка
«Stop» кладётся в половину строки, противоположную клику, который её взвёл.
Включение — по-прежнему один клик: гейт только на разрушительном направлении.

## Модули — статус
| # | Модуль | Статус |
|---|--------|--------|
| 1 | Notifications Overlay | ✅ |
| 2 | Status Indicator | ✅ (показывает и прогресс экспорта) |
| 3 | Smart Folders | ✅ |
| 4 | Gallery + плеер + редактор | ✅ |
| 5 | Hotkey HUD | 📋 не начат |
| 6 | Performance Monitor | 📋 не начат |

## Известные грабли
- `→` и прочий не-ASCII в `print()` падает на cp1252-консоли — писать `->`.
- Python 3.14 не тянет PyQt6 в этом окружении; нужен 3.11.
- `shutil.move` на Windows при `WinError 32` **молча копирует** и не удаляет
  исходник — так библиотека обросла дублями на 26 ГБ. В `smart_folders` теперь
  `os.replace` с ретраями и явным cross-volume путём. Не возвращать `shutil.move`.
- `_Row` в быстром меню срабатывает по **отпусканию** — это часть защиты
  Instant Replay, не менять на press.

## Тесты
Unit-тесты лежат в `tests/` и покрывают миграцию/атомарность настроек,
snapshot/restore OBS и криптографический контракт update feed:

```bash
py -3.11 -m unittest discover -s tests -v
```

Для UI по-прежнему используются offscreen-проверки:
```python
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, r"D:\projects\OBSPlay")
```
и прогон через `py -3.11`. Так покрыты: связка оверлей↔плеер, фуллскрин,
плитка экспорта, очередь и отмена, SAFE-01, сортировка, переименование,
экспорт кадра, hover-превью, переезд файлов в Smart Folders.

## Что дальше (из аудита)
Не сделано осознанно: вкладка Gallery в настройках (ждёт переноса настроек из
OBS), автоочистка библиотеки по квоте, мультивыбор и клавиатурная навигация в
панели, автоскрытие контролов в фуллскрине, защита хоткея
`toggle_replay_buffer` (сейчас выключает буфер одной клавишей мимо подтверждения).
