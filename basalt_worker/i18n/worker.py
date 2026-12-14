"""Locale entries for the Worker pane and the Model card pane.

This module is a per-domain directory file: it only carries data — a
:data:`MESSAGES` mapping of semantic keys to four ``(en, zh-Hans, fr, ru)``
sentences. The ``tr`` lookup lives in :mod:`basalt_worker.i18n`; nothing here
translates at import time. Placeholders are named (``{name}``) and every
translation of a key must repeat exactly the English placeholder set.
"""

from __future__ import annotations

__all__ = ["MESSAGES"]

#: ``key -> (English, 简体中文, français, русский)``. English is the baseline.
MESSAGES: dict[str, tuple[str, str, str, str]] = {
    # --- Worker pane: sections and static copy ---------------------------------
    "worker.stale": (
        "Horde data may be out of date; showing the last known record.",
        "Horde 数据可能已过期；当前显示最后已知记录。",
        "Les données de la horde sont peut-être obsolètes ; le dernier enregistrement connu est affiché.",
        "Данные Horde могут быть устаревшими; показана последняя известная запись.",
    ),
    "worker.record.empty": (
        "The horde does not know this worker yet: it is created under its name on the first pop.",
        "Horde 尚不认识这个 Worker：首次 pop 时会以它的名字创建。",
        "La horde ne connaît pas encore ce worker : il sera créé sous son nom au premier pop.",
        "Horde пока не знает этого воркера: он будет создан под своим именем при первом pop.",
    ),
    "worker.record.title": (
        "On the horde",
        "Horde 上的记录",
        "Sur la horde",
        "На Horde",
    ),
    "worker.controls.title": (
        "Controls",
        "操作",
        "Commandes",
        "Управление",
    ),
    "worker.controls.start": ("Start", "启动", "Démarrer", "Запустить"),
    "worker.controls.stop": ("Stop", "停止", "Arrêter", "Остановить"),
    "worker.controls.maintenance_on": (
        "Maintenance on",
        "开启维护",
        "Activer la maintenance",
        "Начать обслуживание",
    ),
    "worker.controls.maintenance_off": (
        "Maintenance off",
        "解除维护",
        "Quitter la maintenance",
        "Завершить обслуживание",
    ),
    "worker.controls.maintenance_placeholder": (
        "Blank uses default message",
        "留空则使用默认消息",
        "Laisser vide pour utiliser le message par défaut",
        "Пусто — сообщение по умолчанию",
    ),
    "worker.info.title": (
        "Edit this worker’s Horde record",
        "编辑此 Worker 的 Horde 记录",
        "Modifier la fiche Horde de ce worker",
        "Изменить запись Horde этого воркера",
    ),
    "worker.info.rename": (
        "Rename on Horde",
        "在 Horde 上重命名",
        "Renommer sur la horde",
        "Переименовать на Horde",
    ),
    "worker.controls.save": (
        "Save on the horde",
        "保存到 Horde",
        "Enregistrer sur la horde",
        "Сохранить на Horde",
    ),
    "worker.messages.title": (
        "Messages from the moderators",
        "来自管理员的消息",
        "Messages des modérateurs",
        "Сообщения от модераторов",
    ),
    "worker.messages.empty": ("No messages.", "暂无消息。", "Aucun message.", "Сообщений нет."),
    "worker.remove.title": ("Remove this worker", "移除此 Worker", "Supprimer ce worker", "Удалить этого воркера"),
    "worker.remove.text": (
        "This deletes the worker and its statistics on the horde. You will be asked to type the worker's name.",
        "这会删除该 Worker 及其在 Horde 上的统计数据。系统会要求你输入该 Worker 的名字以确认。",
        "Cette action supprime le nœud et ses statistiques sur Horde. Saisissez le nom du nœud pour confirmer.",
        "Это удалит воркер и его статистику на Horde. Затем вас попросят ввести имя воркера для подтверждения.",
    ),
    "worker.remove.delete": ("Delete worker…", "删除 Worker…", "Supprimer le worker…", "Удалить воркер…"),
    "worker.remove.delete_named": (
        "Delete {name}…",
        "删除 {name}…",
        "Supprimer {name}…",
        "Удалить {name}…",
    ),
    "worker.workers.title": ("Your workers", "你的 Worker", "Vos workers", "Ваши воркеры"),
    "worker.workers.note": (
        "Select a row to inspect it. Controls above always manage the configured worker.",
        "选择一行以查看详情。上方操作始终作用于已配置的 Worker。",
        "Sélectionnez une ligne pour l'inspecter. Les commandes ci-dessus gèrent toujours le worker configuré.",
        "Выберите строку для просмотра. Управление выше всегда относится к настроенному воркеру.",
    ),
    "worker.workers.empty": (
        "No workers loaded; refresh the Horde pane to fetch this key's workers.",
        "尚未加载任何 Worker；请刷新 Horde 面板以获取此密钥的 Worker。",
        "Aucun worker chargé ; actualisez le volet Horde pour récupérer les workers de cette clé.",
        "Воркеры не загружены; обновите панель Horde, чтобы получить воркеры этого ключа.",
    ),
    "worker.workers.detail_title": (
        "Selected record (inspection only): {name}",
        "已选记录（仅查看）：{name}",
        "Enregistrement sélectionné (consultation seule) : {name}",
        "Выбранная запись (только просмотр): {name}",
    ),
    # --- Worker pane: dynamic state and facts ----------------------------------
    "worker.state.requesting": (
        "Requesting jobs as {name}",
        "正以 {name} 请求任务",
        "Demande de tâches en tant que {name}",
        "Запрос задач от имени {name}",
    ),
    "worker.state.maintenance_hint": (
        "Start resumes jobs. Clearing maintenance alone leaves the worker stopped.",
        "启动后才会恢复任务。仅解除维护时 Worker 仍处于停止状态。",
        "Démarrer reprend les tâches. Retirer seulement la maintenance laisse le worker arrêté.",
        "Запуск возобновит задачи. Только снятие обслуживания оставит воркер остановленным.",
    ),
    "worker.fact.agent": (
        "bridge agent {agent} (fixed)",
        "桥接代理 {agent}（固定）",
        "agent de pont {agent} (fixe)",
        "мостовой агент {agent} (фиксирован)",
    ),
    "worker.uptime.just_started": (
        "just started",
        "刚刚启动",
        "vient de démarrer",
        "только что запущен",
    ),
    "worker.uptime.days": ("{days}d {hours}h", "{days}天 {hours}小时", "{days} j {hours} h", "{days} д {hours} ч"),
    "worker.uptime.hours": (
        "{hours}h {minutes}m",
        "{hours}小时{minutes}分",
        "{hours} h {minutes} min",
        "{hours} ч {minutes} мин",
    ),
    "worker.uptime.minutes": ("{minutes}m", "{minutes}分钟", "{minutes} min", "{minutes} мин"),
    # --- Worker pane: short labels ---------------------------------------------
    "worker.value.yes": ("yes", "是", "oui", "да"),
    "worker.value.no": ("no", "否", "non", "нет"),
    "worker.value.online": ("online", "在线", "en ligne", "в сети"),
    "worker.value.offline": ("offline", "离线", "hors ligne", "не в сети"),
    "worker.value.unknown": ("unknown", "未知", "inconnu", "неизвестно"),
    "worker.label.id": ("id", "ID", "id", "id"),
    "worker.label.online": ("online", "在线", "en ligne", "онлайн"),
    "worker.label.trusted": ("trusted", "可信", "approuvé", "доверенный"),
    "worker.label.flagged": ("flagged", "被标记", "signalé", "помечен"),
    "worker.label.suspicion": ("suspicion", "可疑度", "suspicion", "подозрение"),
    "worker.label.uncompleted_jobs": (
        "uncompleted jobs",
        "未完成任务",
        "tâches non terminées",
        "незавершённые задачи",
    ),
    "worker.label.nonconformant": (
        "nonconformant replies",
        "不合规回复",
        "réponses non conformes",
        "несоответствующие ответы",
    ),
    "worker.label.maintenance": ("maintenance", "维护", "maintenance", "обслуживание"),
    "worker.label.paused": ("paused", "已暂停", "en pause", "на паузе"),
    "worker.label.team": ("team", "团队", "équipe", "команда"),
    "worker.label.agent": ("agent", "代理", "agent", "агент"),
    "worker.label.contact": ("contact", "联系方式", "contact", "контакт"),
    "worker.label.ip": ("ip", "IP", "ip", "IP"),
    "worker.label.info": ("info", "简介", "info", "инфо"),
    "worker.label.name": ("name", "名称", "nom", "имя"),
    "worker.label.models": ("models", "模型", "modèles", "модели"),
    "worker.label.threads": ("threads", "线程", "threads", "потоки"),
    "worker.label.uptime": ("uptime", "运行时长", "durée de session", "время работы"),
    # --- Model card pane --------------------------------------------------------
    "model_card.empty": (
        "No model card has been derived yet.",
        "尚未生成模型卡。",
        "Aucune fiche de modèle n'a encore été dérivée.",
        "Карта модели ещё не сформирована.",
    ),
    "model_card.edit_title": (
        "Capabilities advertised to Horde",
        "向 Horde 声明的能力",
        "Capacités déclarées à la horde",
        "Возможности, заявляемые Horde",
    ),
    "model_card.field.model_name": (
        "Advertised model name",
        "声明的模型名称",
        "Nom de modèle déclaré",
        "Заявленное имя модели",
    ),
    "model_card.field.max_length": (
        "Maximum output tokens (1–16,384)",
        "最大输出 token 数（1–16,384）",
        "Nombre maximal de tokens de sortie (1–16,384)",
        "Максимум выходных токенов (1–16,384)",
    ),
    "model_card.field.image_transports": (
        "Image transports (comma-separated; blank = auto)",
        "图像传输方式（逗号分隔；留空 = 自动）",
        "Transports d'images (séparés par des virgules ; vide = auto)",
        "Транспорты изображений (через запятую; пусто = авто)",
    ),
    "model_card.field.priority_usernames": (
        "Priority usernames (comma-separated)",
        "优先用户名（逗号分隔）",
        "Noms d'utilisateur prioritaires (séparés par des virgules)",
        "Приоритетные имена пользователей (через запятую)",
    ),
    "model_card.field.tools_max_temperature": (
        "Tools maximum temperature",
        "工具最大温度",
        "Température maximale des outils",
        "Максимальная температура инструментов",
    ),
    "model_card.source.default": ("default", "默认值", "par défaut", "по умолчанию"),
    "model_card.source.engine": ("engine", "引擎", "moteur", "движок"),
    "model_card.source.user": ("user", "用户设置", "utilisateur", "пользователь"),
    "model_card.source.probe": ("probe", "检测结果", "détection", "проверка"),
    "model_card.source.horde": ("horde", "Horde", "Horde", "Horde"),
    "model_card.apply": ("Apply", "应用", "Valider", "Задать"),
    "model_card.auto": ("Auto", "自动", "Auto", "Авто"),
    "model_card.suggestions_title": (
        "Model name suggestions",
        "模型名称建议",
        "Suggestions de nom de modèle",
        "Предложения имени модели",
    ),
    "model_card.preview_title": (
        "Job request sent to Horde",
        "发送到 Horde 的任务请求",
        "Requête de tâche envoyée à la horde",
        "Запрос задачи, отправляемый в Horde",
    ),
    "model_card.reset": (
        "Reset all card overrides",
        "重置全部卡片覆盖项",
        "Réinitialiser tous les remplacements de la fiche",
        "Сбросить все переопределения карты",
    ),
    "model_card.status.ready": ("READY", "就绪", "PRÊT", "ГОТОВО"),
    "model_card.status.not_ready": ("NOT READY", "未就绪", "PAS PRÊT", "НЕ ГОТОВО"),
    "model_card.status.readiness": (
        "Readiness: {status}",
        "就绪状态：{status}",
        "Préparation : {status}",
        "Готовность: {status}",
    ),
    "model_card.status.stale": (
        "Horde facts stale; suggestions may be outdated.",
        "Horde 数据已过期；建议可能过时。",
        "Données de la horde obsolètes ; les suggestions peuvent être périmées.",
        "Данные Horde устарели; предложения могут быть неактуальными.",
    ),
    "model_card.status.awaiting": (
        "Override saved; waiting for runtime card rebuild. Preview shows the last advertised body.",
        "覆盖已保存；等待运行时重建卡片。预览显示最近一次声明的请求体。",
        "Remplacement enregistré ; en attente de la reconstruction de la fiche par le runtime. "
        "L'aperçu montre le dernier corps déclaré.",
        "Переопределение сохранено; ожидается перестроение карты средой выполнения. "
        "В предпросмотре — последнее заявленное тело запроса.",
    ),
    "model_card.field.context_length": (
        "Context length · read-only",
        "上下文长度 · 只读",
        "Longueur de contexte · lecture seule",
        "Длина контекста · только чтение",
    ),
    "model_card.jobs.chat": ("Chat", "对话", "Dialogue", "Чат"),
    "model_card.jobs.prompt": ("Prompt", "生成", "Prompt", "Промпт"),
    "model_card.jobs.chat_full": ("Chat jobs", "对话任务", "Tâches de dialogue", "Чат-задачи"),
    "model_card.jobs.prompt_full": ("Prompt jobs", "生成任务", "Tâches de prompt", "Промпт-задачи"),
    "model_card.jobs.on": ("On", "开", "Activé", "Вкл."),
    "model_card.jobs.off": ("Off", "关", "Désactivé", "Выкл."),
    "model_card.jobs.available": ("available", "可用", "disponible", "доступно"),
    "model_card.jobs.unavailable": ("unavailable", "不可用", "indisponible", "недоступно"),
    "model_card.jobs.line": (
        "{label} jobs · preference {preference} · effective {effective}",
        "{label}任务 · 偏好 {preference} · 实际 {effective}",
        "Tâches {label} · préférence {preference} · réel {effective}",
        "{label}-задачи · предпочтение {preference} · фактически {effective}",
    ),
    "model_card.jobs.change": (
        "Change {label} preference",
        "更改{label}偏好",
        "Changer la préférence {label}",
        "Изменить предпочтение для «{label}»",
    ),
    "model_card.fields.none": (
        "No advertised fields.",
        "没有已声明的字段。",
        "Aucun champ déclaré.",
        "Заявленных полей нет.",
    ),
    "model_card.current.unavailable": (
        "Current advertised value: unavailable",
        "当前声明值：不可用",
        "Valeur actuellement déclarée : indisponible",
        "Текущее заявленное значение: недоступно",
    ),
    "model_card.current.value": (
        "Current advertised value: {value} tokens · {source}",
        "当前声明值：{value} token · {source}",
        "Valeur actuellement déclarée : {value} tokens · {source}",
        "Текущее заявленное значение: {value} токенов · {source}",
    ),
    "model_card.suggestion.apply": (
        "Apply suggestion · {value}",
        "应用建议 · {value}",
        "Appliquer la suggestion · {value}",
        "Применить предложение · {value}",
    ),
    "model_card.preview.none": (
        "No pop body preview available.",
        "暂无 pop 请求体预览。",
        "Aucun aperçu du corps de pop disponible.",
        "Предпросмотр тела pop недоступен.",
    ),
}
