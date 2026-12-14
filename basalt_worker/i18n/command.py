"""CLI help, the argparse description, and the CLI's own stderr notes.

English is the baseline copy: every other column must carry the same named
``{placeholders}`` as the English text, otherwise the loader drops that column
for that one message and shows English instead. Flags, ``--version`` output,
argument names, pane names and exit codes are machine-facing and stay as-is.
"""

MESSAGES = {
    "command.usage": ("usage: ", "用法：", "utilisation : ", "использование: "),
    "command.options": ("options", "选项", "options", "параметры"),
    "command.help": (
        "show this help message and exit",
        "显示此帮助并退出",
        "afficher cette aide et quitter",
        "показать эту справку и выйти",
    ),
    "command.error": ("error", "错误", "erreur", "ошибка"),
    "command.unknown": ("unrecognized arguments", "无法识别的参数", "arguments non reconnus", "неизвестные параметры"),
    "command.missing": ("expected one argument", "需要一个参数值", "une valeur est requise", "требуется значение"),
    "command.invalid": (
        "invalid choice: {value} (choose from {names})",
        "无效选项：{value}（可选：{names}）",
        "choix invalide : {value} (choisir parmi {names})",
        "недопустимое значение: {value} (варианты: {names})",
    ),
    "command.description": (
        "BasaltWorker - the Basalt <-> AI-Horde text-worker bridge with a terminal interface.",
        "BasaltWorker 通过终端界面管理文本任务，连接 Basalt 与 AI Horde。",
        "BasaltWorker sert de pont entre Basalt et AI Horde pour les tâches de texte depuis le terminal.",
        "BasaltWorker — мост текстового воркера Basalt <-> AI-Horde с терминальным интерфейсом.",
    ),
    "command.help_version": (
        "print the version line and exit",
        "打印版本行并退出",
        "affiche la ligne de version puis quitte",
        "печатает строку версии и выходит",
    ),
    "command.help_config_dir": (
        "use DIR as the configuration directory (sets {env} to its absolute path)",
        "将 DIR 用作配置目录（把 {env} 设为其绝对路径）",
        "utilise DIR comme répertoire de configuration (définir {env} à son chemin absolu)",
        "использует DIR как каталог конфигурации (устанавливает {env} в его абсолютный путь)",
    ),
    "command.help_screenshot": (
        "write one SVG screenshot per pane into PATH (a demo session) and exit",
        "把每个面板的一张 SVG 截图写入 PATH（演示会话）后退出",
        "écrit une capture SVG par volet dans PATH (une session de démonstration) puis quitte",
        "записывает по SVG-снимку каждой панели в PATH (демонстрационный сеанс) и выходит",
    ),
    "command.help_pane": (
        "with --screenshot: only this pane (one of: {names})",
        "与 --screenshot 同用：仅此面板（可选：{names}）",
        "avec --screenshot : uniquement ce volet (au choix : {names})",
        "вместе с --screenshot: только эта панель (варианты: {names})",
    ),
    "command.error_settings": (
        "basalt-worker: cannot load settings: {exc}",
        "basalt-worker：无法加载设置：{exc}",
        "basalt-worker : impossible de charger les réglages : {exc}",
        "basalt-worker: не удалось загрузить настройки: {exc}",
    ),
    "command.error_readonly": (
        "basalt-worker: another instance owns the worker; this session is read-only.",
        "basalt-worker：另一个实例正在运行此工作节点；本会话为只读。",
        "basalt-worker : une autre instance détient le worker ; cette session est en lecture seule.",
        "basalt-worker: воркером владеет другой экземпляр; этот сеанс только для чтения.",
    ),
}
