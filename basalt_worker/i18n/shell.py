"""Display copy of the interface's common shell (app, modals, widgets, pane framework).

Each key maps to a ``(en, zh-Hans, fr, ru)`` tuple — English first as the
baseline. Entries use named placeholders only; raw data (worker names, paths,
statuses returned by the horde) is substituted, never translated. Internal
keys (alert keys, actions, bindings) are not translated at all.
"""

from __future__ import annotations

MESSAGES = {
    # --- sidebar-specific short titles (nav.* pane titles live in navigation.py) -------
    "shell.nav.model_card": ("Models", "模型", "Modèles", "Модели"),
    "shell.nav.logs": ("Logs", "日志", "Journaux", "Журналы"),
    "shell.nav.engine_config": ("Config & weights", "配置与权重", "Config. et poids", "Конфиг. и веса"),
    # --- footer bindings and modal buttons (keys and actions stay English) ------------
    "shell.key.dashboard": ("Dashboard", "仪表盘", "Vue", "Обзор"),
    "shell.key.settings": ("Settings", "设置", "Régl.", "Опции"),
    "shell.key.logs": ("Logs", "日志", "Logs", "Лог"),
    "shell.key.toggle_worker": ("Start/stop", "启动/停止", "Dém./arrêt", "Запуск/стоп"),
    "shell.key.refresh": ("Refresh", "刷新", "Actualiser", "Обновить"),
    "shell.key.quit": ("Quit/exit", "退出", "Quitter", "Выход"),
    "shell.key.select": ("Select", "选择", "Choisir", "Выбрать"),
    "shell.key.close": ("Close", "关闭", "Fermer", "Закрыть"),
    "shell.key.cancel": ("Cancel", "取消", "Annuler", "Отмена"),
    "shell.modal.confirm": ("Confirm", "确认", "Confirmer", "Подтвердить"),
    "shell.modal.ok": ("OK", "确定", "OK", "ОК"),
    "shell.modal.require_text": (
        'Type "{text}" to confirm.',
        "输入“{text}”以确认。",
        "Tapez « {text} » pour confirmer.",
        "Введите «{text}» для подтверждения.",
    ),
    "shell.modal.enter_hint": (
        "Enter confirms. Escape cancels.",
        "Enter 确认，Escape 取消。",
        "Entrée confirme. Échap annule.",
        "Enter подтверждает, Escape отменяет.",
    ),
    # --- header and overlay ------------------------------------------------------------
    "shell.header.pending": (
        " · Pending: {count}",
        " · 待处理：{count}",
        " · En attente : {count}",
        " · Ожидают: {count}",
    ),
    "shell.overlay.too_small": (
        "Terminal too small — BasaltWorker needs at least {need_w}×{need_h}; this terminal is {have_w}×{have_h}.",
        "终端太小 — BasaltWorker 至少需要 {need_w}×{need_h}；当前终端为 {have_w}×{have_h}。",
        "Terminal trop petit — BasaltWorker demande au moins {need_w}×{need_h} ; ce terminal fait {have_w}×{have_h}.",
        "Терминал слишком мал — BasaltWorker требуется не менее {need_w}×{need_h}; этот терминал — {have_w}×{have_h}.",
    ),
    "shell.notify.starting_worker": (
        "Starting worker",
        "Worker 正在启动",
        "Worker en cours de démarrage",
        "Worker запускается",
    ),
    # --- confirmations ------------------------------------------------------------------
    "shell.confirm.engine.stop.title": ("Stop the engine?", "停止引擎？", "Arrêter le moteur ?", "Остановить движок?"),
    "shell.confirm.engine.stop.body": (
        "The engine stops and stays down until it is launched again.",
        "引擎将停止，直至再次启动。",
        "Le moteur s'arrête et reste éteint jusqu'à son prochain lancement.",
        "Движок остановится и не заработает, пока его не запустят снова.",
    ),
    "shell.confirm.engine.restart.title": (
        "Restart the engine?",
        "重启引擎？",
        "Redémarrer le moteur ?",
        "Перезапустить движок?",
    ),
    "shell.confirm.engine.restart.body": (
        "The engine restarts; in managed mode the worker pauses around it.",
        "引擎将重启；托管模式下 Worker 会随之暂停。",
        "Le moteur redémarre ; en mode géré, le worker se met en pause pendant ce temps.",
        "Движок перезапустится; в управляемом режиме Worker на это время приостановится.",
    ),
    "shell.confirm.engine.switch_model.title": (
        "Switch the model?",
        "切换模型？",
        "Changer de modèle ?",
        "Сменить модель?",
    ),
    "shell.confirm.engine.switch_model.body": (
        "The engine loads another model; serving pauses while it loads.",
        "引擎将加载另一个模型；加载期间暂停服务。",
        "Le moteur charge un autre modèle ; le service se met en pause pendant le chargement.",
        "Движок загрузит другую модель; на время загрузки обслуживание приостановится.",
    ),
    "shell.confirm.quit.title": (
        "Quit BasaltWorker?",
        "退出 BasaltWorker？",
        "Quitter BasaltWorker ?",
        "Выйти из BasaltWorker?",
    ),
    "shell.confirm.quit.body.draining": (
        "Running jobs finish first (up to {drain} s); the horde is then told the worker is in maintenance.",
        "先等运行中的任务完成（最多 {drain} 秒）；随后会告知 Horde，该 Worker 已进入维护状态。",
        "Les tâches en cours se terminent d'abord (jusqu'à {drain} s) ; le horde est ensuite informé que le worker est en maintenance.",
        "Сначала завершатся текущие задачи (до {drain} с); затем Horde будет сообщено, что Worker переведён в обслуживание.",
    ),
    "shell.confirm.quit.body.stopped": (
        "BasaltWorker will close.",
        "BasaltWorker 即将关闭。",
        "BasaltWorker va se fermer.",
        "BasaltWorker будет закрыт.",
    ),
    "shell.confirm.quit.body.default": (
        "The horde is told the worker is in maintenance.",
        "将告知 Horde，该 Worker 已进入维护状态。",
        "Le horde est informé que le worker est en maintenance.",
        "Horde будет сообщено, что Worker переведён в обслуживание.",
    ),
    "shell.action.quit": ("Quit", "退出", "Quitter", "Выйти"),
    "shell.confirm.stop.title": ("Stop the worker?", "停止 Worker？", "Arrêter le worker ?", "Остановить Worker?"),
    "shell.confirm.stop.body": (
        "Running jobs finish first (up to {drain} s). The horde is then told the worker is in maintenance.",
        "先等运行中的任务完成（最多 {drain} 秒）。随后会告知 Horde，该 Worker 已进入维护状态。",
        "Les tâches en cours se terminent d'abord (jusqu'à {drain} s). Le horde est ensuite informé que le worker est en maintenance.",
        "Сначала завершатся текущие задачи (до {drain} с). Затем Horde будет сообщено, что Worker переведён в обслуживание.",
    ),
    "shell.action.stop": ("Stop", "停止", "Arrêter", "Остановить"),
    "shell.confirm.maintenance.title": (
        "Maintenance on?",
        "开启维护？",
        "Activer la maintenance ?",
        "Включить обслуживание?",
    ),
    "shell.confirm.maintenance.body": (
        "The worker stops; running jobs finish first. The horde is told: {text}.",
        "Worker 将停止；先等运行中的任务完成。将告知 Horde：{text}。",
        "Le worker s'arrête ; les tâches en cours se terminent d'abord. Le horde est informé : {text}.",
        "Worker остановится; сначала завершатся текущие задачи. Horde будет сообщено: {text}.",
    ),
    "shell.confirm.delete.title": (
        "Delete this worker?",
        "删除该 Worker？",
        "Supprimer ce worker ?",
        "Удалить этого Worker?",
    ),
    "shell.confirm.delete.body": (
        "This deletes '{name}' and its statistics on the horde. Type the worker's name to confirm.",
        "这会删除“{name}”及其在 Horde 上的统计信息。输入 Worker 名称以确认。",
        "Ceci supprime « {name} » et ses statistiques sur le horde. Tapez le nom du worker pour confirmer.",
        "Будут удалены «{name}» и его статистика на Horde. Введите имя Worker для подтверждения.",
    ),
    "shell.action.delete": ("Delete", "删除", "Supprimer", "Удалить"),
    "shell.confirm.overwrite.title": (
        "Overwrite config?",
        "覆盖配置？",
        "Écraser la configuration ?",
        "Перезаписать конфигурацию?",
    ),
    "shell.action.overwrite": ("Overwrite", "覆盖", "Écraser", "Перезаписать"),
    # --- errors and alerts ---------------------------------------------------------------
    "shell.error.refused": ("Refused", "已拒绝", "Refusé", "Отклонено"),
    "shell.error.action_refused": ("{action} refused", "{action} 被拒绝", "{action} refusé", "{action}: отклонено"),
    "shell.error.horde_no_reply.title": (
        "No reply from Horde",
        "Horde 无响应",
        "Pas de réponse du horde",
        "Нет ответа от Horde",
    ),
    "shell.error.horde_no_reply.body": (
        "The result is unknown. Refresh the worker record before retrying.",
        "结果未知。请先刷新 Worker 记录再重试。",
        "Le résultat est inconnu. Actualisez la fiche du worker avant de réessayer.",
        "Результат неизвестен. Обновите запись Worker перед повторной попыткой.",
    ),
    "shell.error.horde_refused.title": (
        "The horde refused",
        "Horde 拒绝了请求",
        "Le horde a refusé",
        "Horde отклонил запрос",
    ),
    "shell.error.horde_refused.body": (
        "status {status}, rc {rc}: {message}",
        "状态 {status}，rc {rc}：{message}",
        "état {status}, rc {rc} : {message}",
        "статус {status}, rc {rc}: {message}",
    ),
    "shell.error.horde_refused.status": (
        "status {status}, rc {rc}",
        "状态 {status}，rc {rc}",
        "état {status}, rc {rc}",
        "статус {status}, rc {rc}",
    ),
    "shell.error.config_changed.title": (
        "Config changed on disk",
        "配置已在磁盘上更改",
        "Configuration modifiée sur le disque",
        "Конфигурация изменена на диске",
    ),
    "shell.error.config_changed.body": (
        "{detail} — Reload, or use Save as.",
        "{detail} — 请重新加载，或使用“另存为”。",
        "{detail} — Rechargez, ou utilisez « Enregistrer sous ».",
        "{detail} — Загрузите заново или используйте «Сохранить как».",
    ),
    "shell.error.invalid_settings.title": (
        "Invalid settings",
        "设置无效",
        "Paramètres invalides",
        "Недопустимые настройки",
    ),
    "shell.error.file_error.title": ("File error", "文件错误", "Erreur de fichier", "Ошибка файла"),
    "shell.error.no_details": ("no details", "无详细信息", "aucun détail", "без подробностей"),
    "shell.error.not_connected.title": ("Not connected", "未连接", "Non connecté", "Нет подключения"),
    "shell.error.not_connected.body": (
        "The runtime is not attached in this session.",
        "本会话未接入运行时。",
        "Le runtime n'est pas attaché dans cette session.",
        "В этом сеансе среда выполнения не подключена.",
    ),
    "shell.error.start_refused": ("Start refused", "启动被拒绝", "Démarrage refusé", "Запуск отклонён"),
    "shell.error.horde_change_refused.title": (
        "The horde refused the change",
        "Horde 拒绝了该更改",
        "Le horde a refusé la modification",
        "Horde отклонил изменение",
    ),
    "shell.alert.queue_full.title": (
        "Action not queued",
        "操作未加入队列",
        "Action non mise en file",
        "Действие не поставлено в очередь",
    ),
    "shell.alert.queue_full.body": (
        "Wait for pending actions to finish.",
        "请等待待处理操作完成。",
        "Attendez la fin des actions en attente.",
        "Дождитесь завершения ожидающих действий.",
    ),
    "shell.alert.horde_unreachable.title": (
        "Horde unreachable",
        "Horde 不可达",
        "Horde injoignable",
        "Horde недоступен",
    ),
    "shell.error.unknown_card_field.title": (
        "Unknown card field",
        "未知的模型卡字段",
        "Champ de fiche inconnu",
        "Неизвестное поле карточки",
    ),
    "shell.error.unknown_card_field.body": (
        "'{field}' is not an override the model card accepts.",
        "“{field}”不是模型卡支持的覆盖字段。",
        "« {field} » n'est pas un champ de surcharge accepté par la fiche de modèle.",
        "«{field}» — не переопределяемое поле карточки модели.",
    ),
    # --- engine config editor ------------------------------------------------------------
    "shell.error.no_config.title": (
        "No config open",
        "未打开配置文件",
        "Aucune configuration ouverte",
        "Конфигурация не открыта",
    ),
    "shell.error.no_config.body": (
        "Open a config file before saving.",
        "保存前请先打开配置文件。",
        "Ouvrez un fichier de configuration avant d'enregistrer.",
        "Перед сохранением откройте файл конфигурации.",
    ),
    "shell.error.wrong_file.title": ("Wrong file", "文件不匹配", "Fichier incorrect", "Неверный файл"),
    "shell.error.wrong_file.body": (
        "The editor is open on {open_path}, not on {path}.",
        "编辑器打开的是 {open_path}，而不是 {path}。",
        "L'éditeur est ouvert sur {open_path}, pas sur {path}.",
        "Редактор открыт для {open_path}, а не для {path}.",
    ),
    "shell.error.config_unsaved.title": (
        "The config was not saved",
        "配置未保存",
        "Configuration non enregistrée",
        "Конфигурация не сохранена",
    ),
    "shell.error.config_not_saved.title": (
        "Config not saved",
        "配置未保存",
        "Configuration non enregistrée",
        "Конфигурация не сохранена",
    ),
    "shell.error.config_not_saved.body_json": (
        "Choose a filename ending in .json.",
        "请选择以 .json 结尾的文件名。",
        "Choisissez un nom de fichier se terminant par .json.",
        "Выберите имя файла с расширением .json.",
    ),
    "shell.error.config_disk_changed.body": (
        "Reload it or choose another destination.",
        "请重新加载或选择其他目标文件。",
        "Rechargez-la ou choisissez une autre destination.",
        "Загрузите её заново или выберите другое место сохранения.",
    ),
    # --- log lines (the Logs pane shows these) --------------------------------------------
    "shell.log.engine_action": (
        "engine action '{action}' answered: {answer}",
        "引擎操作“{action}”已应答：{answer}",
        "action moteur « {action} » répondue : {answer}",
        "действие движка «{action}» ответило: {answer}",
    ),
    "shell.log.config_saved": (
        "engine config saved ({path}); restart Basalt to apply it",
        "引擎配置已保存（{path}）；重启 Basalt 后生效。",
        "configuration moteur enregistrée ({path}) ; redémarrez Basalt pour l'appliquer",
        "конфигурация движка сохранена ({path}); перезапустите Basalt для применения",
    ),
    "shell.log.horde_key_saved": (
        "horde API key saved and active in this session",
        "Horde API 密钥已保存并在本会话生效。",
        "clé API du horde enregistrée et active dans cette session",
        "API-ключ Horde сохранён и активен в этом сеансе",
    ),
    "shell.error.horde_rejected_key": (
        "the horde rejected the key (status {status}, rc {rc})",
        "Horde 拒绝了该密钥（状态 {status}，rc {rc}）",
        "le horde a refusé la clé (état {status}, rc {rc})",
        "Horde отклонил ключ (статус {status}, rc {rc})",
    ),
}
