#!/bin/bash
# Дисковый watchdog: не дать / умереть так, чтобы postgres/конвейер встали.
# Порог 85% — тихая авточистка; после чистки всё ещё >=90% — громкий алерт
# в journal (prio err) + флаг-файл. Запускается таймером раз в 30 минут.
set -u
THRESH_CLEAN=85
THRESH_ALERT=90
USE=$(df --output=pcent / | tail -1 | tr -dc '0-9')
FLAG=/run/disk-watchdog.alert

clean() {
    journalctl --vacuum-size=300M >/dev/null 2>&1
    rm -rf /root/.cache/pip /root/.npm/_cacache \
           /root/.gradle/caches/transforms-* \
           /root/.cache/typescript 2>/dev/null
    # старые логи в воркспейсах конвейера (сами воркспейсы чистит _tmp_gc)
    find /tmp/oc-builds -name "*.log" -mtime +1 -delete 2>/dev/null
}

if [ "$USE" -lt "$THRESH_CLEAN" ]; then
    rm -f "$FLAG"
    exit 0
fi

logger -t disk-watchdog "диск ${USE}% >= ${THRESH_CLEAN}% — автоочистка"
clean
USE2=$(df --output=pcent / | tail -1 | tr -dc '0-9')

if [ "$USE2" -ge "$THRESH_ALERT" ]; then
    echo "$(date -Is) disk ${USE2}% after cleanup (threshold ${THRESH_ALERT}%)" > "$FLAG"
    logger --priority user.err -t disk-watchdog \
        "КРИТИЧНО: диск ${USE2}% даже после очистки — вручную: du -xh / | sort -rh | head"
else
    rm -f "$FLAG"
    logger -t disk-watchdog "после очистки ${USE2}% — норма"
fi
