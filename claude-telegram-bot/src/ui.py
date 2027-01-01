"""Bot-facing strings (one table per `ui_lang`) and the friendly status line. Pure: no I/O."""

LANGS = ("en", "ru")

# tool name -> phase key; unknown tools and MCP tools fall back to "work"
TOOL_PHASE = {
    "Read": "read", "Glob": "search", "Grep": "search", "LS": "read",
    "Bash": "work", "BashOutput": "work", "KillShell": "work",
    "Edit": "edit", "MultiEdit": "edit", "Write": "edit", "NotebookEdit": "edit",
    "WebSearch": "web", "WebFetch": "web",
    "Task": "agent", "Agent": "agent",
    "TodoWrite": "plan",
}

S = {
    "en": {
        "ph.think": "🧠 Thinking…", "ph.read": "📖 Reading files…", "ph.search": "🔎 Searching…",
        "ph.work": "⚙️ Working…", "ph.edit": "✏️ Making changes…", "ph.web": "🌐 Searching the web…",
        "ph.agent": "👥 Bringing in a helper…", "ph.plan": "📝 Making a plan…", "ph.write": "✍️ Writing the answer…",
        "sec": "{s} s", "min": "{m} min {s} s", "mins": "{m} min",
        "help": "Each topic is its own Claude Code session. Write in a topic (or in All messages: a new topic is "
                "created). Photos, files and voice notes work.\n\n"
                "/cd <path> - working directory (starts a new session)\n/new - new session\n"
                "/stop - stop the running task\n/status - session info\n"
                "/verbose - detailed progress (tool calls) on/off\n"
                "/quiet - quiet topic on/off: only the final answer stays, progress lives in the status line\n"
                "/rename <title> - rename the topic\n/icon <emoji> - topic icon (/icon - list, /icon off - remove)\n/delete - delete the topic (the Claude session file stays on disk)",
        "cmd.new": "Start a new Claude session in this topic", "cmd.stop": "Stop the running Claude in this topic",
        "cmd.status": "Session, cwd, running?", "cmd.cd": "Set working directory: /cd <path>",
        "cmd.verbose": "Detailed progress on/off", "cmd.quiet": "Quiet topic: only the final answer stays",
        "cmd.rename": "Rename this topic: /rename <title>",
        "cmd.delete": "Delete this topic and forget its session", "cmd.help": "How this bot works",
        "lock.toast": "🔒 Locked: unlock with Face ID first",
        "lock.btn": "🔓 Unlock (Face ID)", "lock.btn_dm": "🔓 Unlock in the private chat",
        "lock.locked": "🔒 The bot is locked ({why}). Messages sent while locked are dropped: unlock, then send again.",
        "lock.why_default": "unlock expired",
        "lock.open": "🔓 Unlocked until {until}. Tap to extend.",
        "lock.unlocked": "🔓 Unlocked until {until}.",
        "lock.stepup": "🔐 Needs a fresh Face ID:\n{what}\n\nApprove and Claude retries it.",
        "lock.approved": "✅ Approved - Claude retries.",
        "lock.killed": "🔒 Bot locked: {why}. Stopped running tasks: {n}.",
        "lock.killed_pending": "⏹ {why}: stopped running tasks: {n}. The bot is not protected yet (no Face ID "
                               "device enrolled), so it keeps working: /unlock to enroll this phone.",
        "lock.enroll": "🔑 Device lock: not protected yet - no Face ID device enrolled, the bot works as usual.\n\n"
                       "Enrollment code: <code>{code}</code> (one use, 10 min)\n\nTap the button → allow biometrics "
                       "→ type the code → Face ID. From then on Telegram input needs your Face ID.",
        "lock.enroll_dm": "🔑 Enrollment code sent to the private chat with the bot.",
        "lock.watch_only": "🔑 Device lock: watch-only - no Face ID, the bot works as usual. A new Telegram login "
                           "locks it; lift on the host terminal: <code>claude-tg lock trust</code>.",
        "lock.held": "🔒 Bot locked: {why}. No Face ID device is enrolled yet, so this lock is lifted only on the "
                     "host terminal: <code>claude-tg lock trust</code> (the new login is yours) or "
                     "<code>claude-tg lock unlock</code>; or enroll with a code from <code>claude-tg lock enroll</code>.",
        "lock.added": "🔑 Add another phone: an enrolled phone opens 🔓 → ➕ Add device (Face ID) and shows a code; "
                      "or <code>claude-tg lock enroll</code> on the host. Codes never come through Telegram once a "
                      "device is enrolled.",
        "in_topic": "/{cmd} works inside a topic.",
        "write_in_topic": "Please write inside a topic: each topic is a separate Claude session.",
        "general_handoff": "Sounds like a big task - opened a topic for it: <link>",
        "bot_loop": "🔁 {n} bot messages in a row with no human here: I stop answering bots in this topic until "
                    "someone writes.",
        "cmd.icon": "Topic icon: /icon <emoji>, /icon off",
        "icon_usage": "Usage: /icon <emoji> or /icon off\nAvailable: {icons}",
        "icon_bad": "😕 Not a topic icon. Available: {icons}", "icon_fail": "😕 Could not change the icon: {e}",
        "rename_usage": "Usage: /rename <title>", "rename_fail": "😕 Could not rename: {e}",
        "delete_fail": "😕 Could not delete: {e}",
        "new": "🆕 New session from the next message. Folder: {cwd}",
        "stopped": "⏹ Stopped.", "btn.stop": "⏹ Stop", "stopped_n": "⏹ Stopped, dropped {n} queued.", "idle": "Nothing is running.",
        "status": "session: {sid}\nfolder: {cwd}\nrunning: {run}\ntitle: {title}\ndetailed progress: {verbose}",
        "yes": "yes", "no": "no", "new_next": "(new on next message)", "queued": ", queued: {n}", "bg": ", background tasks: {n}",
        "cd_show": "Folder: {cwd}\nUsage: /cd <path>", "cd_bad": "😕 Not a folder: {path}",
        "cd_ok": "📁 Folder: {path}\nA new session starts with the next message.",
        "verbose_on": "🔍 Detailed progress on: tool calls are shown.",
        "verbose_off": "✨ Detailed progress off: short status only.",
        "quiet_on": "🤫 Quiet topic: progress shows in the status line and disappears; only the final answer stays.",
        "quiet_off": "💬 Quiet off: text between steps is posted as messages again.",
        "restart_rerun": "↻ The bot restarted mid-run - running this message again.",
        "restart_resend": "⚠️ The bot restarted and this message was not answered. Please resend it.",
        "restart_ok": "♻️ Bot restarted: {rev}",
        "restart_down": "💔 Bot restarted but is not running ({state}). Fix it over SSH: `claude-tg logs`.",
        "restart_busy": "⚠️ Restart skipped: the bot was still busy after {s} s.",
        "session_lost": "(previous session not found - started a new one)",
        "empty": "(empty answer)", "more_parts": "… {n} more parts in answer.md",
        "err": "😕 Something went wrong: {why}",
        "denied": "🚫 Not allowed in auto mode: {tool}",
        "leak": "🔒 Answer hidden: it contained internal materials.",
        "leak_file": "🔒 File not sent: it contains internal materials.",
        "triage_button": "🔎 Investigation", "triage_show": "🔎 Investigating: {event}",
        "triage_repeat": "🔁 Repeat #{n}: {event}",
        "why.no_result": "Claude stopped without an answer.", "why.settings": "this topic must run with {path}, but it is missing or not JSON - not started.", "why.claude": "Claude reported an error.",
        "why.bridge": "internal bot error.", "why.download": "could not download the attachment.",
        "why.stt_missing": "voice notes need the model-cli skill (github.com/nvaikus/skills/tree/main/model-cli).",
        "why.stt_failed": "could not transcribe the voice note.",
        "skip": "📎 Attachment not downloaded: {name} ({kind}, {size}) - {why}\n{fix}",
        "skip.why.too_big": "the file is larger than 20 MB, the bot cannot download it via the Bot API.",
        "skip.why.local_down": "the file is larger than 20 MB and the local Bot API server does not respond.",
        "skip.why.failed": "download error: {e}.",
        "skip.fix.too_big": "What to do: send a link to it (Google Drive, iCloud) or a compressed or split copy under "
                            "20 MB. Bot owner: a local Bot API server raises the limit to 2 GB (claude-tg doctor, "
                            "row local_api).",
        "skip.fix.local_down": "What to do: start the server (claude-tg local-api status; often TELEGRAM_API_ID / "
                               "TELEGRAM_API_HASH are missing from env_files), then send the file again.",
        "skip.fix.failed": "What to do: send the file again.",
        "mb": "{n} MB", "mb.unknown": "size unknown",
        "kind.photo": "photo", "kind.document": "file", "kind.video": "video", "kind.animation": "GIF",
        "kind.voice": "voice note", "kind.audio": "audio", "kind.video_note": "video note",
    },
    "ru": {
        "ph.think": "🧠 Думаю…", "ph.read": "📖 Изучаю файлы…", "ph.search": "🔎 Ищу…",
        "ph.work": "⚙️ Работаю…", "ph.edit": "✏️ Вношу правки…", "ph.web": "🌐 Ищу в интернете…",
        "ph.agent": "👥 Подключаю помощника…", "ph.plan": "📝 Составляю план…", "ph.write": "✍️ Пишу ответ…",
        "sec": "{s} с", "min": "{m} мин {s} с", "mins": "{m} мин",
        "help": "Каждая тема - отдельная сессия Claude Code. Пишите в теме (или во «Всех сообщениях» - тогда "
                "создастся новая тема). Можно слать фото, файлы и голосовые.\n\n"
                "/cd <путь> - рабочая папка (начинает новую сессию)\n/new - новая сессия\n"
                "/stop - остановить текущую задачу\n/status - информация о сессии\n"
                "/verbose - подробный ход работы вкл/выкл\n"
                "/quiet - тихая тема вкл/выкл: остаётся только итоговый ответ, ход работы - в строке статуса\n"
                "/rename <название> - переименовать тему\n/icon <эмодзи> - иконка темы (/icon - список, /icon off - убрать)\n/delete - удалить тему (файл сессии Claude останется)",
        "cmd.new": "Новая сессия Claude в этой теме", "cmd.stop": "Остановить Claude в этой теме",
        "cmd.status": "Сессия, папка, идёт ли работа", "cmd.cd": "Рабочая папка: /cd <путь>",
        "cmd.verbose": "Подробный ход работы вкл/выкл", "cmd.quiet": "Тихая тема: остаётся только итоговый ответ",
        "cmd.rename": "Переименовать тему: /rename <название>",
        "cmd.delete": "Удалить тему и забыть сессию", "cmd.help": "Как работает бот",
        "lock.toast": "🔒 Заблокировано: сначала разблокируйте Face ID",
        "lock.btn": "🔓 Разблокировать (Face ID)", "lock.btn_dm": "🔓 Разблокировать в личке",
        "lock.locked": "🔒 Бот заблокирован ({why}). Сообщения, отправленные под блокировкой, не выполняются: "
                       "разблокируйте и отправьте снова.",
        "lock.why_default": "истёк срок разблокировки",
        "lock.open": "🔓 Разблокировано до {until}. Нажмите, чтобы продлить.",
        "lock.unlocked": "🔓 Разблокировано до {until}.",
        "lock.stepup": "🔐 Нужен свежий Face ID:\n{what}\n\nПодтвердите - Claude повторит.",
        "lock.approved": "✅ Подтверждено - Claude повторяет.",
        "lock.killed": "🔒 Бот заблокирован: {why}. Остановлено задач: {n}.",
        "lock.killed_pending": "⏹ {why}: остановлено задач: {n}. Бот ещё не защищён (нет устройства с Face ID), "
                               "поэтому продолжает работать: /unlock - подключить этот телефон.",
        "lock.enroll": "🔑 Блокировка устройством: защита ещё не включена - нет устройства с Face ID, бот работает "
                       "как обычно.\n\nКод подключения: <code>{code}</code> (одноразовый, 10 мин)\n\nНажмите кнопку → "
                       "разрешите биометрию → введите код → Face ID. Дальше ввод из Telegram требует вашего Face ID.",
        "lock.enroll_dm": "🔑 Код подключения отправлен в личку с ботом.",
        "lock.watch_only": "🔑 Блокировка устройством: только наблюдение - без Face ID, бот работает как обычно. "
                           "Новый вход в Telegram блокирует бота; снять в терминале хоста: <code>claude-tg lock trust</code>.",
        "lock.held": "🔒 Бот заблокирован: {why}. Устройства с Face ID ещё нет, поэтому снять блокировку можно только "
                     "в терминале хоста: <code>claude-tg lock trust</code> (новый вход ваш) или "
                     "<code>claude-tg lock unlock</code>; или подключить телефон кодом из <code>claude-tg lock enroll</code>.",
        "lock.added": "🔑 Ещё один телефон: на подключённом телефоне 🔓 → ➕ Добавить устройство (Face ID) покажет код; "
                      "или <code>claude-tg lock enroll</code> на хосте. Когда устройство уже подключено, коды через "
                      "Telegram не приходят.",
        "in_topic": "/{cmd} работает внутри темы.",
        "write_in_topic": "Пишите, пожалуйста, внутри темы: каждая тема - отдельная сессия Claude.",
        "general_handoff": "Звучит как большая задача — завёл под неё топик: <link>",
        "bot_loop": "🔁 Уже {n} сообщений от ботов подряд без людей: перестаю отвечать ботам в этой теме, пока "
                    "кто-нибудь не напишет.",
        "cmd.icon": "Иконка темы: /icon <эмодзи>, /icon off",
        "icon_usage": "Так: /icon <эмодзи> или /icon off\nДоступные: {icons}",
        "icon_bad": "😕 Такой иконки для темы нет. Доступные: {icons}", "icon_fail": "😕 Не удалось сменить иконку: {e}",
        "rename_usage": "Так: /rename <название>", "rename_fail": "😕 Не удалось переименовать: {e}",
        "delete_fail": "😕 Не удалось удалить: {e}",
        "new": "🆕 Со следующего сообщения - новая сессия. Папка: {cwd}",
        "stopped": "⏹ Остановлено.", "btn.stop": "⏹ Стоп", "stopped_n": "⏹ Остановлено, убрано из очереди: {n}.",
        "idle": "Сейчас ничего не выполняется.",
        "status": "сессия: {sid}\nпапка: {cwd}\nработает: {run}\nназвание: {title}\nподробный режим: {verbose}",
        "yes": "да", "no": "нет", "new_next": "(новая со следующего сообщения)", "queued": ", в очереди: {n}", "bg": ", фоновых задач: {n}",
        "cd_show": "Папка: {cwd}\nТак: /cd <путь>", "cd_bad": "😕 Это не папка: {path}",
        "cd_ok": "📁 Папка: {path}\nСо следующего сообщения начнётся новая сессия.",
        "verbose_on": "🔍 Подробный режим включён: видны все шаги.",
        "verbose_off": "✨ Подробный режим выключен: только короткий статус.",
        "quiet_on": "🤫 Тихая тема: ход работы виден в строке статуса и исчезает, остаётся только итоговый ответ.",
        "quiet_off": "💬 Тихий режим выключен: текст между шагами снова приходит сообщениями.",
        "restart_rerun": "↻ Бот перезапустился во время ответа - выполняю это сообщение заново.",
        "restart_resend": "⚠️ Бот перезапустился, и на это сообщение не ответил. Пришлите его ещё раз.",
        "restart_ok": "♻️ Бот перезапущен: {rev}",
        "restart_down": "💔 Бот перезапущен, но не работает ({state}). Чинить по SSH: `claude-tg logs`.",
        "restart_busy": "⚠️ Перезапуск отменён: бот был занят дольше {s} с.",
        "session_lost": "(прошлая сессия не нашлась - начал новую)",
        "empty": "(пустой ответ)", "more_parts": "… ещё частей: {n}, всё целиком в answer.md",
        "err": "😕 Не получилось: {why}",
        "denied": "🚫 Авторежим не разрешил: {tool}",
        "leak": "🔒 Ответ скрыт: в нём были внутренние материалы.",
        "leak_file": "🔒 Файл не отправлен: в нём внутренние материалы.",
        "triage_button": "🔎 Разбор", "triage_show": "🔎 Разбираюсь: {event}",
        "triage_repeat": "🔁 Повтор #{n}: {event}",
        "why.no_result": "Claude остановился, не дав ответа.", "why.settings": "этот топик запускается только с {path}, а он отсутствует или не JSON - не запускаю.", "why.claude": "Claude сообщил об ошибке.",
        "why.bridge": "внутренняя ошибка бота.", "why.download": "не удалось скачать вложение.",
        "why.stt_missing": "для голосовых нужен скилл model-cli (github.com/nvaikus/skills/tree/main/model-cli).",
        "why.stt_failed": "не удалось распознать голосовое.",
        "skip": "📎 Вложение не скачано: {name} ({kind}, {size}) - {why}\n{fix}",
        "skip.why.too_big": "файл больше 20 МБ, бот не может скачать его через Bot API.",
        "skip.why.local_down": "файл больше 20 МБ, а локальный Bot API сервер не отвечает.",
        "skip.why.failed": "ошибка скачивания: {e}.",
        "skip.fix.too_big": "Что сделать: пришлите ссылку на файл (Google Drive, iCloud) или сжатую либо разрезанную "
                            "копию меньше 20 МБ. Владельцу бота: локальный Bot API сервер поднимает лимит до 2 ГБ "
                            "(claude-tg doctor, строка local_api).",
        "skip.fix.local_down": "Что сделать: запустите сервер (claude-tg local-api status; часто в env_files нет "
                               "TELEGRAM_API_ID / TELEGRAM_API_HASH), потом пришлите файл ещё раз.",
        "skip.fix.failed": "Что сделать: пришлите файл ещё раз.",
        "mb": "{n} МБ", "mb.unknown": "размер неизвестен",
        "kind.photo": "фото", "kind.document": "файл", "kind.video": "видео", "kind.animation": "GIF",
        "kind.voice": "голосовое", "kind.audio": "аудио", "kind.video_note": "видеокружок",
    },
}


def lang(cfg: dict) -> str:
    v = (cfg.get("ui_lang") or "en").lower()
    return v if v in LANGS else "en"


def t(lng: str, key: str, **kw) -> str:
    s = S.get(lng, S["en"]).get(key) or S["en"][key]
    return s.format(**kw) if kw else s


def tool_phase(name: str) -> str:
    return TOOL_PHASE.get(name or "", "work")


def elapsed(lng: str, sec: float) -> str:
    """Coarse steps so the timer alone edits the status rarely: 15 s under 1 min, 30 s under 2 min, then minutes."""
    s = int(sec)
    s = s // 15 * 15 if s < 60 else s // 30 * 30 if s < 120 else s // 60 * 60
    if s < 60:
        return t(lng, "sec", s=s)
    return t(lng, "min", m=s // 60, s=s % 60) if s % 60 else t(lng, "mins", m=s // 60)


def status_line(lng: str, phase: str, sec: float, show_after: float = 15.0) -> str:
    """One short line: phase phrase + a subtle elapsed time once the run takes a while."""
    line = t(lng, "ph." + phase)
    return f"{line} · {elapsed(lng, sec)}" if sec >= show_after else line


def reason(text: str, n: int = 160) -> str:
    """First meaningful line of an error, shortened - the full text goes to logs / verbose mode."""
    line = next((x.strip() for x in (text or "").splitlines() if x.strip()), "")
    return line if len(line) <= n else line[: n - 1] + "…"
