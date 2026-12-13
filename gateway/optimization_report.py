"""Show measured effects for the current process without exposing requests or session identifiers."""

from collections import Counter
from datetime import datetime
from html import escape

from .ui_locale import tr

_TAIL_BYTES = 1 << 20


def summarize(journal, since: datetime) -> Counter:
    """Read a bounded tail. Count agent requests separately from internal steps and marked probes."""
    counts = Counter()
    sessions = set()
    adopted = set()
    successful = set()
    steps = Counter()
    for row in journal.newest_events(_TAIL_BYTES):
        try:
            if datetime.fromisoformat(row["at"]) < since:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if row.get("diagnostic"):
            counts["diagnostic"] += 1
            continue
        kind = row.get("optimization")
        ok = row.get("outcome") == "ok"
        operation = row.get("operation_id")
        session = row.get("session_tag")
        if row.get("module_step") and not kind:
            if ok and isinstance(operation, str):
                steps[operation] += 1
        else:
            counts["requests"] += 1
            if isinstance(session, str):
                sessions.add(session)
            if kind in ("search", "suggest"):
                counts[kind] += 1
            elif kind in ("run", "workflow"):
                counts["attempts"] += 1
                if ok:
                    counts["runs"] += 1
                    if isinstance(session, str):
                        adopted.add(session)
                    if isinstance(operation, str):
                        successful.add(operation)
                    saved = row.get("projection_saved_bytes")
                    if type(saved) is int and 0 <= saved < 2**63:
                        counts["bytes"] += saved
        if row.get("before_hook_applied") or row.get("after_hook_applied"):
            counts["hooks"] += 1
            if row.get("before_hook_changed") or row.get("after_hook_changed"):
                counts["changed"] += 1
        # All joined clients observe the same failed upstream request.
        if row.get("error_code") == "upstream_timeout" and not row.get("joined"):
            counts["timeouts"] += 1
        if row.get("singleflight_candidate"):
            counts["eligible"] += 1
            counts["joined"] += int(bool(row.get("joined")))
        if isinstance(row.get("cache_hit"), bool):
            counts["cache_reads"] += 1
            counts["cache_hits"] += int(row["cache_hit"])
    counts["sessions"] = len(sessions)
    counts["adopted"] = len(adopted)
    counts["combined"] = sum(max(0, steps[op] - 1) for op in successful)
    return counts


def usage_panel(counts: Counter) -> str:
    """Render fixed bilingual labels. Keep estimates separate from measured JSON sizes."""
    pairs = (
        ("Запросы агентов", "requests", None),
        ("Поиски оптимизаций", "search", None),
        ("Запросы подсказок", "suggest", None),
        ("Успешные запуски / попытки", "runs", "attempts"),
        ("Сессии с успешным запуском / все с меткой", "adopted", "sessions"),
        ("Дополнительные шаги в одном запросе", "combined", None),
        ("Изменено хуками / обработано", "changed", "hooks"),
        ("Объединено / допущено к singleflight", "joined", "eligible"),
        ("Из кеша / проверок кеша", "cache_hits", "cache_reads"),
        ("Сокращение JSON, байт", "bytes", None),
        ("Таймауты сервисов", "timeouts", None),
        ("Исключено диагностических записей", "diagnostic", None),
    )
    fields = []
    for label, key, denominator in pairs:
        number = str(counts[key])
        if denominator:
            number += f" / {counts[denominator]}"
        fields.append(f'<div><dt>{escape(tr(label))}</dt><dd>{escape(number)}</dd></div>')
    return f"""<section data-ag-width="fill" aria-labelledby="usage-title">
<h2 id="usage-title">{tr("Использование оптимизаций")}</h2>
<p class="muted">{tr("С запуска профиля, не более 1 МиБ последних записей. Диагностика исключена по метке клиента.")}</p>
<dl class="diagnostic-fields">{"".join(fields)}</dl>
<p class="muted">{tr("Байты сравниваются с полным JSON той же выдачи. Шаги модуля не означают экономию времени.")}</p>
</section>"""
