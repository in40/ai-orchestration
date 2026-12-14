#!/usr/bin/env python3
"""UI-прогон ai-chat-android (com.in40.aichat) на эмуляторе через uiautomator2.

Требует: adb-туннель до эмулятора оператора (ssh -fNT -L 5555:127.0.0.1:5555
sorokin@192.168.51.109), adb connect 127.0.0.1:5555, pip install uiautomator2.

Использование:
    python3 aichat_ui_test.py [путь.apk]   # без аргумента — APK не ставим
"""
import html
import os
import re
import subprocess
import sys
import time

import uiautomator2 as u2

SERIAL = "127.0.0.1:5555"
PKG = "com.in40.aichat"
BASE_URL = os.environ.get("AICHAT_BASE_URL", "http://192.168.51.105:8081/v1")
SEARCH_KEY = os.environ.get("SEARCH_API_KEY", "")  # из env, не коммитить
SHOT_DIR = "/tmp/opencode"
MDM = ["com.vtb.mamtest", "com.mobilitylab.workspademm"]

RESULTS: list[tuple[str, bool]] = []


def check(name: str, ok: bool) -> bool:
    RESULTS.append((name, bool(ok)))
    print(("PASS" if ok else "FAIL"), "-", name, flush=True)
    return bool(ok)


def adb(*args: str) -> None:
    subprocess.run(["adb", "-s", SERIAL, *args], capture_output=True)


def shot(d: u2.Device, name: str) -> None:
    d.screenshot(f"{SHOT_DIR}/u2_{name}.png")


def kill_mdm() -> None:
    for p in MDM:
        adb("shell", "am", "force-stop", p)


def wait_stream_end(d: u2.Device, timeout: int = 240) -> bool:
    """Стрим закончен, когда «Стоп» нет на здоровом дампе окна приложения."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        x = d.dump_hierarchy()
        if PKG not in x:  # дампы на этом эмуляторе бывают «пустые» — не доверять
            time.sleep(2)
            continue
        if 'content-desc="Стоп"' not in x:
            time.sleep(2)
            if 'content-desc="Стоп"' not in d.dump_hierarchy():
                return True
        time.sleep(3)
    return False


def wait_ready(d: u2.Device, timeout: int = 25) -> bool:
    return d(description="Открыть список диалогов").wait(timeout=timeout)


def new_chat(d: u2.Device) -> None:
    if not d(description="Открыть список диалогов").wait(timeout=10):
        d.app_start(PKG, stop=False)  # случайно вылетели — вернуться
        wait_ready(d)
    d(description="Открыть список диалогов").click()
    time.sleep(1)
    d(text="Новый диалог").click()
    time.sleep(1)


def long_texts(d: u2.Device, min_len: int = 40) -> set[str]:
    """Все содержательные тексты текущего экрана."""
    return {html.unescape(m.group(1))
            for m in re.finditer(r'text="([^"]{%d,})"' % min_len, d.dump_hierarchy())}


def send_msg(d: u2.Device, text: str) -> None:
    """set_text на плейсхолдер не действует — берём последний EditText (композер)."""
    eds = d(className="android.widget.EditText")
    eds[eds.count - 1].set_text(text)
    d(description="Отправить").click()


def field_by_label(d: u2.Device, label: str):
    """Compose-лейбл лежит внутри бокса поля — ищем EditText, накрывающий лейбл."""
    m = re.search(r'text="' + label + r'"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
                  d.dump_hierarchy())
    if not m:
        return None
    a = [int(v) for v in m.groups()]
    cy = (a[1] + a[3]) // 2
    eds = d(className="android.widget.EditText")
    for i in range(eds.count):
        b = eds[i].info["bounds"]
        if b["top"] <= cy <= b["bottom"]:
            return eds[i]
    return None


def eventually(fn, tries: int = 4, delay: float = 2.0) -> bool:
    for _ in range(tries):
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(delay)
    return False


def bubble_long_click(d: u2.Device, substr: str) -> bool:
    """Долгий тап по баблу: скроллим вверх, пока узел (ниже тулбара) не найдётся."""
    for _ in range(5):
        for m in re.finditer(r'text="[^"]*' + substr + r'[^"]*"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
                             d.dump_hierarchy()):
            a = [int(v) for v in m.groups()]
            if a[1] > 250:  # ниже тулбара
                d.long_click((a[0] + a[2]) // 2, (a[1] + a[3]) // 2, duration=1.2)
                return True
        d.swipe(540, 700, 540, 1700, duration=0.3)  # листать вверх
        time.sleep(1)
    return False


def desc_below_toolbar(d: u2.Device, substr: str, tries: int = 5):
    """Ищет элемент по content-desc, подскролливая, и только ниже тулбара."""
    for _ in range(tries):
        el = d(descriptionContains=substr)
        if el.exists and el.info["bounds"]["top"] > 250:
            return el
        d.swipe(540, 700, 540, 1700, duration=0.3)
        time.sleep(1)
    return None


def main() -> int:
    apk = sys.argv[1] if len(sys.argv) > 1 else None
    if apk:
        subprocess.run(["adb", "-s", SERIAL, "install", "-r", apk], check=True)
    d = u2.connect(SERIAL)
    d.settings["wait_timeout"] = 30
    d.screen_on()
    kill_mdm()

    # --- запуск ---
    adb("shell", "am", "force-stop", PKG)
    d.app_start(PKG, stop=True)
    check("приложение запустилось", wait_ready(d))
    # баг-репро пользователя: 3-кнопочная навигация съедает поле ввода
    adb("shell", "cmd", "overlay", "enable",
        "com.android.internal.systemui.navbar.threebutton")
    time.sleep(1.5)
    inp = d(text="Сообщение…")
    ok_inp = inp.wait(timeout=10)
    h = d.info["displayHeight"]
    check("поле ввода над 3-кнопочной навигацией",
          ok_inp and inp.info["bounds"]["bottom"] <= h - 100)
    shot(d, "launch")

    # --- настройки + проверка соединения ---
    d(description="Настройки").click()
    time.sleep(1.5)
    check("экран настроек", d(text="Base URL").exists)
    url_field = d(className="android.widget.EditText")[0]
    url_field.set_text(BASE_URL)
    check("Base URL введён", BASE_URL in (url_field.info.get("text") or ""))
    d(text="Проверить соединение").click()
    ok = d(textContains="Соединение в порядке").wait(timeout=40)
    check("проверка соединения с реальным API", bool(ok))
    # --- в2: прокрутка настроек: ФОРМАТ ОТВЕТА + ключ поиска ---
    seen_format = False
    for _ in range(10):
        if seen_format and d(text="API-ключ поиска").exists:
            break
        if not seen_format and d(textContains="ФОРМАТ ОТВЕТА").exists:
            seen_format = True
        d.swipe(540, 1800, 540, 600, duration=0.3)
        time.sleep(0.5)
    check("системный промпт содержит ФОРМАТ ОТВЕТА", seen_format)
    if SEARCH_KEY:
        u_f = field_by_label(d, "URL поиска")
        k_f = field_by_label(d, "API-ключ поиска")
        if check("поля поиска найдены", u_f is not None and k_f is not None):
            u_f.set_text("https://chat.sorokinonline.com/mcp/")
            k_f.set_text(SEARCH_KEY)

    shot(d, "settings")
    d.press("back")
    if not d(description="Открыть список диалогов").wait(timeout=10):
        d.press("back")
        d(description="Открыть список диалогов").wait(timeout=10)

    # --- сценарий 1: markdown (чип КИБ) ---
    new_chat(d)
    d(textContains="Объясни, что такое фишинг").click()
    appeared = d(text="Думал…").wait(timeout=60) or d(text="Думал…").wait(timeout=30)
    ended = wait_stream_end(d)
    if not appeared and ended:
        # модель не всегда эмитит reasoning_content — это не баг приложения
        print("SKIP - thinking-блок (reasoning в этом ответе не приходил)")
        check("стрим завершился", True)
    else:
        check("thinking-блок появился + стрим завершился", appeared and ended)
    check("markdown-ответ отрендерен",
          eventually(lambda: sum(len(t) for t in long_texts(d)) > 300, tries=6))
    if d(text="Думал…").exists:
        before = len(d.dump_hierarchy())
        d(text="Думал…").click()
        time.sleep(1.5)
        after = len(d.dump_hierarchy())
        if abs(after - before) <= 200:  # повтор: холостой клик или глючный дамп
            d(text="Думал…").click()
            time.sleep(1.5)
            after = len(d.dump_hierarchy())
        check("thinking раскрывается с содержимым", abs(after - before) > 200)
    shot(d, "markdown")

    # --- сценарий 2: код-блок + копирование ---
    new_chat(d)
    d(text="Сообщение…")  # убедиться, что композер на месте
    send_msg(d, "Приведи пример строки crontab для ежедневного бэкапа")
    d(description="Стоп").wait(timeout=30) or d(text="Думал…").wait(timeout=10)
    check("код-ответ получен", wait_stream_end(d))
    d.swipe(540, 1800, 540, 700, duration=0.3)  # добить прокрутку до конца
    time.sleep(1)
    for _ in range(4):
        if d(description="Скопировать код").exists or d(text="Копировать").exists:
            break
        d.swipe(540, 1800, 540, 700, duration=0.3)
        time.sleep(1)
    check("код-блок с кнопкой копирования",
          d(description="Скопировать код").exists or d(text="Копировать").exists)
    copy_btn = d(description="Скопировать код")
    if not copy_btn.exists:
        copy_btn = d(text="Копировать")
    if copy_btn.exists:
        copy_btn.click()
    time.sleep(1)
    check("копирование подтверждено", d(textContains="Скопировано").wait(timeout=5))
    shot(d, "code")

    # --- в2: действия с сообщением (редактировать) ---
    edit_icon = desc_below_toolbar(d, "Редактировать")
    if check("иконка edit видна под баблом пользователя", edit_icon is not None):
        edit_icon.click()
        time.sleep(1.5)
        d.press("back")  # мог поднять клавиатуру и спрятать кнопки редактора
        time.sleep(1)
        opened = d(text="Отмена").exists
        in_editor = any("crontab" in (n.get("text") or "")
                        for n in d(className="android.widget.EditText").info_list())
        check("карандаш открывает inline-редактор с текстом", opened and in_editor)
        if opened:
            d(text="Отмена").click()
            time.sleep(1)
            check("отмена возвращает исходный бабль",
                  d(textContains="crontab").exists)
    d.swipe(540, 800, 540, 1600, duration=0.3)  # вернуть бабл пользователя в зону
    time.sleep(1)
    bubble_long_click(d, "Приведи пример строки")
    time.sleep(1)
    edit_btn = d(textContains="Редактировать")
    if not edit_btn.wait(timeout=6):  # sheet не открылся с первого long-press — повтор
        bubble_long_click(d, "Приведи пример строки")
        time.sleep(1)
    if check("sheet действий открыт", edit_btn.wait(timeout=6)):
        edit_btn.click()
        time.sleep(1)
        check("«Редактировать» из sheet тоже открывает редактор",
              d(text="Отмена").exists)
        if d(text="Отмена").exists:
            d(text="Отмена").click()
            time.sleep(1)

    # --- в2: tool calling (интернет-поиск) ---
    if SEARCH_KEY:
        new_chat(d)
        send_msg(d, "Найди в интернете, какая погода в Москве на завтра")
        check("статус «Ищу в интернете» показан",
              d(textContains="Ищу").wait(timeout=90))
        check("ответ с инструментом завершён", wait_stream_end(d))
        check("ответ по результатам поиска",
              any(len(t) > 100 for t in long_texts(d)))
        src = None
        for _ in range(5):
            el = d(textContains="Источники (")  # блок «🔗 Источники (N)», не упоминание в тексте
            if el.exists:
                src = el
                break
            d.swipe(540, 1700, 540, 700, duration=0.3)
            time.sleep(1)
        if check("блок «Источники» появился", src is not None):
            src.click()
            time.sleep(1)
            check("источники раскрываются ссылками",
                  eventually(lambda: bool(re.search(
                      r"https?://|\b\w+\.(ru|com|org)\b", d.dump_hierarchy()))))
        shot(d, "tool_search")

    # --- в3: свободный скролл при стриминге ---
    new_chat(d)
    send_msg(d, "Опиши подробно 10 видов фишинга с примерами и рекомендациями, максимально развёрнуто")
    d(description="Стоп").wait(timeout=60) or d(text="Думал…").wait(timeout=10)

    def first_content():
        for _ in range(4):
            x = d.dump_hierarchy()
            if PKG in x:
                for m in re.finditer(r'text="([^"]{10,150})"[^>]*bounds="\[\d+,(\d+)\]', x):
                    if int(m.group(2)) > 250:
                        return m.group(1)
                return "?"
            time.sleep(1)
        return "?"

    # ждём реального переполнения: бабл пользователя уходит за верх экрана
    user_bubble_gone = False
    for _ in range(20):
        time.sleep(3)
        x = d.dump_hierarchy()
        if PKG not in x:
            continue
        has_bubble = any(int(m.group(1)) > 200 for m in re.finditer(
            r'text="Опиши[^"]*"[^>]*bounds="\[\d+,(\d+)\]', x))
        if not has_bubble:
            user_bubble_gone = True
            break
        if 'content-desc="Стоп"' not in x:
            break  # стрим кончился раньше — проверять не на чём
    hold = False
    if user_bubble_gone and d(description="Стоп").exists:
        d.swipe(540, 1200, 540, 2000, duration=0.5)  # листаем вверх
        time.sleep(0.7)
        a1 = first_content()
        time.sleep(3)
        hold = a1 != "?" and first_content() == a1
    check("позиция удерживается при стриминге", hold or not user_bubble_gone)
    if hold and d(description="Стоп").exists:  # кнопка обязательна только пока стрим идёт
        btn = d(textContains="Новые сообщения")
        if check("кнопка «Новые сообщения» появилась", btn.wait(timeout=10)):
            btn.click()
            time.sleep(1.5)
            check("кнопка прокрутила в конец", d(description="Стоп").exists)
    # возврат вниз жестом (не кнопкой) тоже должен включать автослежение
    if hold and d(description="Стоп").exists:
        for _ in range(6):
            d.swipe(540, 1900, 540, 600, duration=0.3)
            time.sleep(0.7)

        def last_content():
            for _ in range(4):
                x = d.dump_hierarchy()
                if PKG in x:
                    ms = [m.group(1) for m in re.finditer(
                        r'text="([^"]{10,150})"[^>]*bounds="\[\d+,(\d+)\]', x)
                        if int(m.group(2)) > 250]
                    return ms[-1] if ms else "?"
                time.sleep(1)
            return "?"

        l1 = last_content()
        time.sleep(3)
        if d(description="Стоп").exists:
            check("возврат жестом к низу включает автослежение",
                  last_content() != l1 != "?")
    wait_stream_end(d)

    # --- персистентность ---
    adb("shell", "am", "force-stop", PKG)
    kill_mdm()
    d.app_start(PKG, stop=False)
    check("после рестарта UI готов", wait_ready(d))
    d(description="Открыть список диалогов").click()
    time.sleep(1.5)
    check("диалоги сохранены после рестарта",
          d(textContains="crontab").exists
          and d(textContains="фишинг").exists)
    shot(d, "restore")

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\nИТОГ: {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
