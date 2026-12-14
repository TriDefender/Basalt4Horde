"""Locale entries for the Dashboard, Jobs and Log panes and the shared job table.

This module is a per-domain directory file: it only carries data — a
:data:`MESSAGES` mapping of semantic keys to four ``(en, zh-Hans, fr, ru)``
sentences. The ``tr`` lookup lives in :mod:`basalt_worker.i18n`; nothing here
translates at import time. Placeholders are named (``{name}``) and every
translation of a key must repeat exactly the English placeholder set. Counts
are rendered as ``label: count`` where Russian or French would otherwise need
plural agreement; English keeps the shipped sentences byte-for-byte.
"""

from __future__ import annotations

__all__ = ["MESSAGES"]

#: ``key -> (English, 简体中文, français, русский)``. English is the baseline.
MESSAGES: dict[str, tuple[str, str, str, str]] = {
    # --- shared job table (Dashboard recent jobs, Jobs pane) --------------------
    "activity.column.state": ("state", "状态", "état", "статус"),
    "activity.column.kind": ("kind", "类型", "type", "тип"),
    "activity.column.model": ("model", "模型", "modèle", "модель"),
    "activity.column.duration": ("duration", "耗时", "durée", "время"),
    "activity.column.reward": ("reward", "奖励", "gain", "кудосы"),
    "activity.column.fault": ("fault", "故障", "erreur", "сбой"),
    # --- shared job states -------------------------------------------------------
    "activity.job_state.running": ("running", "运行中", "en cours", "в работе"),
    "activity.job_state.submitted": ("submitted", "已提交", "soumise", "отправлено"),
    "activity.job_state.faulted": ("faulted", "已故障", "en échec", "с ошибкой"),
    "activity.job_state.cancelled": ("cancelled", "已取消", "annulée", "отменена"),
    "activity.job_state.abandoned": ("abandoned", "已放弃", "abandonnée", "прервана"),
    # --- Dashboard: status cards and gestures ------------------------------------
    "activity.card.worker": ("Worker", "工作节点", "Nœud", "Воркер"),
    "activity.card.engine": ("Engine", "引擎", "Moteur", "Движок"),
    "activity.card.kudos": ("Kudos", "Kudos", "Kudos", "Кудосы"),
    "activity.card.horde": ("Horde", "Horde", "Horde", "Horde"),
    "activity.action.start": ("Start", "启动", "Démarrer", "Запустить"),
    "activity.action.stop": ("Stop", "停止", "Arrêter", "Остановить"),
    "activity.action.dismiss": ("Dismiss", "忽略", "Ignorer", "Скрыть"),
    "activity.alert.warning": ("warning", "警告", "avertissement", "предупреждение"),
    "activity.alert.info": ("info", "信息", "information", "информация"),
    "activity.alert.error": ("error", "错误", "erreur", "ошибка"),
    # --- Dashboard: first-run card (its initial compose values) ------------------
    "activity.firstrun.title": ("Not set up", "尚未配置", "Non configuré", "Не настроено"),
    "activity.firstrun.value": (
        "No horde API key yet",
        "还没有 Horde API 密钥",
        "Pas encore de clé API Horde",
        "Ключ API Horde пока не задан",
    ),
    "activity.firstrun.hint": (
        "Set the key → Settings",
        "去设置页配置密钥",
        "Définir la clé → Réglages",
        "Указать ключ → Настройки",
    ),
    # --- Dashboard: sections and empty states ------------------------------------
    "activity.section.recent_jobs": ("Recent jobs", "最近任务", "Tâches récentes", "Недавние задачи"),
    "activity.section.alerts": ("Alerts", "告警", "Alertes", "Оповещения"),
    "activity.empty.jobs": (
        "No jobs yet. First pop registers this worker.",
        "还没有任务。首次请求任务时将注册此工作节点。",
        "Aucune tâche. Le premier pop enregistre ce worker.",
        "Задач пока нет. Первый pop зарегистрирует этого воркера.",
    ),
    "activity.empty.alerts": ("No alerts.", "暂无告警。", "Aucune alerte.", "Оповещений нет."),
    # --- Dashboard: uptime ---------------------------------------------------------
    "activity.uptime.just_started": ("just started", "刚刚启动", "vient de démarrer", "только что запущен"),
    "activity.uptime.hours": (
        "uptime {hours}h {minutes}m",
        "已运行 {hours}小时{minutes}分",
        "en service depuis {hours} h {minutes} min",
        "время работы: {hours} ч {minutes} мин",
    ),
    "activity.uptime.minutes": (
        "uptime {minutes}m",
        "已运行 {minutes}分钟",
        "en service depuis {minutes} min",
        "время работы: {minutes} мин",
    ),
    # --- Dashboard: engine card ----------------------------------------------------
    "activity.engine.loading": (
        "loading {percent}%",
        "加载中 {percent}%",
        "chargement {percent} %",
        "загрузка {percent}%",
    ),
    "activity.engine.managed": ("managed", "托管", "géré", "управляемый"),
    "activity.engine.attached": ("attached", "外接", "rattaché", "подключённый"),
    # --- Dashboard: kudos card -----------------------------------------------------
    "activity.kudos.hint": (
        "{per_job} kudos/job · {per_hour} kudos/hr · {jobs} jobs · {faults} faults",
        "{per_job} Kudos/任务 · {per_hour} Kudos/时 · 任务：{jobs} · 故障：{faults}",
        "kudos/tâche : {per_job} · kudos/h : {per_hour} · tâches : {jobs} · échecs : {faults}",
        "кудосы/задача: {per_job} · кудосы/ч: {per_hour} · задач: {jobs} · сбоев: {faults}",
    ),
    # --- Dashboard: horde card -----------------------------------------------------
    "activity.horde.not_listed": ("not listed", "未上榜", "non répertorié", "нет в списке"),
    "activity.horde.kudos": ("{kudos} kudos", "{kudos} Kudos", "{kudos} kudos", "кудосы: {kudos}"),
    "activity.horde.poll_failed": (
        "the last poll failed",
        "上次轮询失败",
        "le dernier sondage a échoué",
        "последний опрос не удался",
    ),
    "activity.horde.no_answer": ("no answer yet", "暂无响应", "pas encore de réponse", "ответа пока нет"),
    "activity.horde.mode.maintenance": (
        "horde maintenance",
        "Horde 维护中",
        "maintenance de la horde",
        "хорда на обслуживании",
    ),
    "activity.horde.mode.invite_only": ("invite only", "仅限邀请", "sur invitation seulement", "только по приглашению"),
    "activity.horde.mode.raid": ("raid", "遭遇突袭", "raid", "рейд"),
    "activity.horde.not_registered": (
        "not on the horde yet",
        "尚未加入 Horde",
        "pas encore sur la horde",
        "пока не в хорде",
    ),
    "activity.horde.online": ("online", "在线", "en ligne", "в сети"),
    "activity.horde.offline": ("offline", "离线", "hors ligne", "не в сети"),
    "activity.horde.listed": ("listed", "已上榜", "répertorié", "в списке"),
    # --- Dashboard: the one next-step card ------------------------------------------
    "activity.next.readonly_title": ("Read-only", "只读", "Lecture seule", "Только чтение"),
    "activity.next.readonly_value": (
        "Owned by another instance",
        "由另一个实例管理",
        "Géré par une autre instance",
        "Управляется другим экземпляром",
    ),
    "activity.next.readonly_hint": ("Inspect the Engine →", "查看引擎 →", "Examiner le moteur →", "Открыть движок →"),
    "activity.next.key_title": ("Missing Horde key", "缺少 Horde 密钥", "Clé Horde manquante", "Нет ключа Horde"),
    "activity.next.key_value": (
        "Add a key to register",
        "添加密钥以注册",
        "Ajoutez une clé pour vous enregistrer",
        "Добавьте ключ для регистрации",
    ),
    "activity.next.key_hint": ("Open Settings →", "打开设置 →", "Ouvrir les réglages →", "Открыть настройки →"),
    "activity.next.engine_title": ("Engine is down", "引擎已停止", "Le moteur est arrêté", "Движок остановлен"),
    "activity.next.engine_value": (
        "Worker cannot serve",
        "工作节点无法接收任务",
        "Le nœud ne peut pas traiter de tâches",
        "Воркер не может работать",
    ),
    "activity.next.engine_hint": ("Check the Engine →", "检查引擎 →", "Vérifier le moteur →", "Проверить движок →"),
    # --- Jobs pane: controls ----------------------------------------------------------
    "activity.filter.all": ("All", "全部", "Tout", "все"),
    "activity.filter.running": ("Running", "运行中", "En cours", "выполняются"),
    "activity.filter.finished": ("Finished", "已提交", "Soumises", "отправлено"),
    "activity.filter.faulted": ("Faulted", "已故障", "Échouées", "с ошибкой"),
    "activity.jobs.filter": ("Filter: {filter}", "筛选：{filter}", "Filtre : {filter}", "Фильтр: {filter}"),
    "activity.jobs.prompt_on": ("Prompt text: on", "提示词：显示", "Prompt : visible", "Промпт: виден"),
    "activity.jobs.prompt_off": (
        "Prompt text: off",
        "提示词：隐藏",
        "Prompt : masqué",
        "Промпт: скрыт",
    ),
    "activity.jobs.count": (
        "{total} jobs · {running} running",
        "{total} 个任务 · {running} 个运行中",
        "Total {total} · en cours {running}",
        "Всего: {total} · в работе: {running}",
    ),
    "activity.jobs.column.state": ("State", "状态", "État", "Состояние"),
    "activity.jobs.column.job": ("Job ID", "任务 ID", "ID de tâche", "ID задачи"),
    "activity.jobs.empty_filtered": (
        "No {filter} jobs.",
        "没有{filter}的任务。",
        "Aucune tâche ({filter}).",
        "Нет задач ({filter}).",
    ),
    # --- Jobs pane: detail and prompt text ---------------------------------------------
    "activity.jobs.detail_title": ("Job detail", "任务详情", "Détail de la tâche", "О задаче"),
    "activity.jobs.detail_of": (
        "Job detail · {job_id}",
        "任务详情 · {job_id}",
        "Détail de la tâche · {job_id}",
        "О задаче · {job_id}",
    ),
    "activity.jobs.select_hint": (
        "Select a job to see its details.",
        "选择一个任务查看详情。",
        "Sélectionnez une tâche pour voir ses détails.",
        "Выберите задачу, чтобы увидеть её сведения.",
    ),
    "activity.jobs.prompt_title": ("Prompt text", "提示词文本", "Texte du prompt", "Текст промпта"),
    "activity.jobs.select_job": ("Select a job.", "选择一个任务。", "Sélectionnez une tâche.", "Выберите задачу."),
    "activity.jobs.nothing_kept": (
        "No prompt text was kept for this job.",
        "此任务未保留提示词文本。",
        "Aucun texte de prompt n'a été conservé pour cette tâche.",
        "Для этой задачи текст промпта не сохранялся.",
    ),
    "activity.jobs.age_s": (
        "started {seconds} s ago",
        "{seconds} 秒前开始",
        "démarrée il y a {seconds} s",
        "запущена {seconds} с назад",
    ),
    "activity.jobs.age_min": (
        "started {minutes} min ago",
        "{minutes} 分钟前开始",
        "démarrée il y a {minutes} min",
        "запущена {minutes} мин назад",
    ),
    "activity.jobs.age_h": (
        "started {hours} h ago",
        "{hours} 小时前开始",
        "démarrée il y a {hours} h",
        "запущена {hours} ч назад",
    ),
    "activity.jobs.usage_prompt": ("prompt {tokens}", "提示词 {tokens}", "prompt {tokens}", "промпт {tokens}"),
    "activity.jobs.usage_completion": (
        "completion {tokens}",
        "补全 {tokens}",
        "complétion {tokens}",
        "завершение {tokens}",
    ),
    "activity.jobs.dropped_none": ("none", "无", "aucun", "нет"),
    "activity.jobs.fact_id": ("id {value}", "ID {value}", "id {value}", "ID {value}"),
    "activity.jobs.fact_kind": ("kind {value}", "类型 {value}", "type {value}", "тип {value}"),
    "activity.jobs.fact_model": ("model {value}", "模型 {value}", "modèle {value}", "модель {value}"),
    "activity.jobs.fact_state": ("state {value}", "状态 {value}", "état {value}", "статус {value}"),
    "activity.jobs.fact_duration": ("duration {value}", "耗时 {value}", "durée {value}", "длительность {value}"),
    "activity.jobs.fact_reward": ("reward {value}", "奖励 {value}", "gain {value}", "награда {value}"),
    "activity.jobs.fact_fault": ("fault {value}", "故障 {value}", "erreur {value}", "сбой {value}"),
    "activity.jobs.fact_finish": ("finish {value}", "结束原因 {value}", "fin {value}", "завершение {value}"),
    "activity.jobs.fact_usage": ("tokens {value}", "令牌 {value}", "jetons {value}", "токены {value}"),
    "activity.jobs.fact_dropped": ("dropped {value}", "已丢弃 {value}", "abandonnés : {value}", "отброшено: {value}"),
    "activity.jobs.fact_progress": (
        "progress posts {value}",
        "进度上报 {value}",
        "publications : {value}",
        "обновлений: {value}",
    ),
    "activity.jobs.fact_prep": ("prep {value}", "请求准备 {value}", "préparation {value}", "подготовка {value}"),
    "activity.jobs.prep_from": (
        "{action} from {source}",
        "{action}（来自 {source}）",
        "{action} via {source}",
        "{action} из {source}",
    ),
    "activity.jobs.prep_source": ("source {source}", "来源 {source}", "source {source}", "источник {source}"),
    "activity.jobs.prep_thinking_budget": (
        "thinking {thinking} ({budget_from})",
        "思维 {thinking}（{budget_from}）",
        "thinking {thinking} ({budget_from})",
        "thinking {thinking} ({budget_from})",
    ),
    "activity.jobs.prep_thinking": (
        "thinking {thinking}",
        "思维 {thinking}",
        "thinking {thinking}",
        "thinking {thinking}",
    ),
    # --- Log pane -----------------------------------------------------------------------
    "activity.logs.level": ("Level: {level}", "级别：{level}", "Niveau : {level}", "Уровень: {level}"),
    "activity.logs.filter_placeholder": ("filter…", "筛选…", "filtrer…", "фильтр…"),
    "activity.logs.follow": ("Follow", "跟随", "Suivre", "Следить"),
    "activity.logs.no_file": (
        "No log file in this session",
        "此会话没有日志文件",
        "Aucun fichier journal dans cette session",
        "В этом сеансе нет файла журнала",
    ),
    "activity.logs.file": ("Log file: {path}", "日志文件：{path}", "Fichier journal : {path}", "Файл журнала: {path}"),
}
