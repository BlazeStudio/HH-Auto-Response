"""Весь путь программы на макете hh: настоящий браузер, но ни одного запроса наружу и ни одного настоящего отклика.

    python tests/e2e_mock_hh.py                 всё
    python tests/e2e_mock_hh.py chats letters   только эти части (их имена — в PARTS внизу)

Нужен браузер: Chrome, Edge или встроенный Chromium (python -m playwright install chromium). Отчёт — строками
ok/BAD, код возврата 1, если что-то не так. Что проверяется: tests/mock_hh.py отдаёт страницы и записывает всё, что
ушло бы работодателю, а здесь сверяем именно это — ответы анкет, письма, сообщения в чатах, файлы и журнал.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # пакет hh_auto лежит в папке проекта
sys.path.insert(0, str(Path(__file__).resolve().parent))

for stream in (sys.stdout, sys.stderr):  # кириллица в консоли Windows
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

from mock_hh import (CITY, DOCUMENTS, RESUME_ID, RESUME_TEXT, FakeLlm, MockChat, MockHh, MockResume,  # noqa: E402
                     YES_NO_DOCUMENTS, use_mock, vacancy, write_config)

from hh_auto.app import EXIT_FATAL, EXIT_OK, fetch_resume, run_background, run_chats, run_market, run_responses  # noqa: E402
from hh_auto.core import control  # noqa: E402
from hh_auto.core.config import load_config  # noqa: E402
from hh_auto.core.logger import setup_logging  # noqa: E402
from hh_auto.hh.chats import ChatStats  # noqa: E402
from hh_auto.hh.runner import RunOptions, Stats  # noqa: E402
from hh_auto.reports.results import ResultsBook  # noqa: E402

results: list[str] = []
LLM = FakeLlm()
BASE = Path(tempfile.mkdtemp(prefix="hh-e2e-"))
_folders = 0


def check(name: str, ok, detail="") -> None:
    line = ("ok " if ok else "BAD") + f" {name}" + (f" — {detail}" if detail and not ok else "")
    results.append(line)
    print(line, flush=True)


@contextmanager
def session(mock: MockHh, **overrides):
    """Отдельная папка данных и настройки на один сценарий — как у человека, который запускает программу впервые."""
    global _folders
    _folders += 1
    root = BASE / f"run{_folders}"
    root.mkdir()  # профиль браузера — тоже внутри: настоящий профиль пользователя не трогаем
    write_config(root / "config.toml", LLM.url, **overrides)
    os.environ["HH_AUTO_HOME"] = str(root)
    use_mock(mock)
    control.reset()
    LLM.requests.clear()
    yield root


def cfg_of(root: Path):
    return load_config(root / "config.toml")


def log_of(root: Path, name: str = "run") -> Path:
    return setup_logging(root / "logs", name=name)


def text_of(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def by_id(sent: list[dict], vacancy_id: str) -> list[dict]:
    return [r for r in sent if r.get("id") == vacancy_id]


def part_responses() -> None:
    mock = MockHh()
    with session(mock, ai__documents_ready=True, ai__context="Ожидаю от 150 000 ₽ на руки") as root:
        log_path = log_of(root)
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        log = text_of(log_path)
        check("отклики: запуск закончился без ошибки", code == EXIT_OK, f"код {code}")
        check("отклики: наружу не ушло ни одного запроса", not mock.outside, mock.outside[:3])
        sent = mock.sent
        for vid, what in (("101", "окно с письмом"), ("103", "письмо за кнопкой «Добавить»"),
                          ("104", "письмо в отдельном окне"), ("105", "другой регион, удалёнка"),
                          ("201", "вторая страница выдачи")):
            records = by_id(sent, vid)
            check(f"отклики: {what}", len(records) == 1 and records[0]["letter"].startswith(FakeLlm.LETTER), records)
        quick = by_id(sent, "102")
        check("отклики: быстрый отклик и письмо следом",
              [r["flow"] for r in quick] == ["quick", "quick_letter"] and quick[1]["letter"].startswith(FakeLlm.LETTER), quick)
        check("отклики: переезд без удалёнки — отказ", not by_id(sent, "106"))
        check("отклики: просьба приложить скан — пропуск", not by_id(sent, "108"))
        check("отклики: без кнопки не откликаемся", not by_id(sent, "109"))
        check("отклики: слово-исключение в названии", not by_id(sent, "110"))
        check("отклики: отдельное окно — пропуск", not by_id(sent, "111"))
        form = by_id(sent, "107")
        check("анкета: отправлена", len(form) == 1, form)
        if form:
            answers = form[0]["answers"]
            check("анкета: документы — согласие по галочке (#18)", answers[0] == [YES_NO_DOCUMENTS[0]], answers[0])
            check("анкета: город из профиля hh", answers[1] == "Живу в городе Москва.", answers[1])
            check("анкета: технологии только из резюме", answers[2] == ["Python", "PostgreSQL"], answers[2])
            check("анкета: письмо приложено", form[0]["letter"].startswith(FakeLlm.LETTER))
        check("итоги: счётчики", stats.applied == 7 and stats.with_letter == 7 and stats.failed == 0,
              f"applied={stats.applied} letter={stats.with_letter} failed={stats.failed} {dict(stats.skipped)}")
        resume = (root / "data" / "resume.txt").read_text(encoding="utf-8")
        check("резюме: город и гражданство из профиля", resume.startswith("Проживает: Москва\nГражданство: Россия\n"),
              resume[:80])
        check("резюме: без телефона и почты", "123-45-67" not in resume and "ivan@" not in resume)
        check("резюме: нейросеть получила город", bool(LLM.asked("Проживает: Москва")))
        check("контекст: дошёл до нейросети", bool(LLM.asked("Ожидаю от 150 000")))
        check("журнал: причина пропуска вложения", "просят приложить документ" in log)
        book = root / "logs" / "responses.xlsx"
        check("отчёт: Excel создан", book.exists())
        if book.exists():
            from openpyxl import load_workbook

            sheets = load_workbook(book, read_only=True).sheetnames
            check("отчёт: листы на месте", {"Сводка", "Откликнулся", "Пропущенные"} <= set(sheets), sheets)
        check("память: state.json", (root / "data" / "state.json").exists())
        check("статистика: stats.json", (root / "data" / "stats.json").exists())
        check("анализ: вакансии выдачи записаны", (root / "data" / "market.json").exists())

        # второй запуск: на те же вакансии не откликаемся
        before = len(mock.sent)
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(), root, stats, log_of(root))
        check("повтор: второй запуск без новых откликов", code == EXIT_OK and len(mock.sent) == before,
              f"код {code}, новых {len(mock.sent) - before}")


def part_documents() -> None:
    """Галочка выключена — анкету не отправляем и говорим, что включить; слова в контексте тоже считаются."""
    pages = [[vacancy(301, "Анкета с документами", "questions", questions=[
        {"kind": "single", "text": DOCUMENTS, "options": YES_NO_DOCUMENTS}])]]
    mock = MockHh(pages=pages)
    with session(mock) as root:
        log_path = log_of(root)
        stats = Stats()
        run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        check("документы: без разрешения анкета не уходит", not mock.sent, mock.sent)
        check("документы: журнал говорит, что включить", "Готов предоставить документы" in text_of(log_path))
    mock = MockHh(pages=[[vacancy(302, "Анкета с документами", "questions", questions=[
        {"kind": "single", "text": DOCUMENTS, "options": YES_NO_DOCUMENTS}])]])
    with session(mock, ai__context="Я готов предоставить все необходимые документы") as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("документы: слова в контексте — разрешение",
              len(mock.sent) == 1 and mock.sent[0]["answers"][0] == [YES_NO_DOCUMENTS[0]], mock.sent)


def part_letters() -> None:
    def pages() -> list[list[dict]]:
        return [[vacancy(401, "Инженер данных", "modal", company="Заря")]]

    mock = MockHh(pages=pages())
    with session(mock, letter__mode="template", letter__template_text="Отклик на {vacancy} в {company}, письмо из настроек.",
                 ai__enabled=False) as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("письмо: готовый текст с подстановкой",
              mock.sent and mock.sent[0]["letter"] == "Отклик на Инженер данных в Заря, письмо из настроек.", mock.sent)

    mock = MockHh(pages=pages())
    with session(mock, letter__mode="generate", ai__enabled=False, letter__generate_timeout=8.0) as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("письмо: кнопка hh «Сгенерировать»", mock.sent and "Сгенерировать" in mock.sent[0]["letter"], mock.sent)

    mock = MockHh(pages=pages())
    mock.no_generate = True
    with session(mock, letter__mode="generate", ai__enabled=True, letter__generate_timeout=2.0) as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("письмо: без подписки пишет нейросеть", mock.sent and mock.sent[0]["letter"].startswith(FakeLlm.LETTER), mock.sent)

    mock = MockHh(pages=pages())
    mock.no_generate = True
    with session(mock, letter__mode="generate", ai__enabled=False, letter__generate_timeout=2.0,
                 letter__fallback_text="Запасной текст письма, он достаточно длинный.") as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("письмо: запасной текст", mock.sent and mock.sent[0]["letter"].startswith("Запасной"), mock.sent)

    mock = MockHh(pages=[[vacancy(402, "Без письма", "optional")]])
    with session(mock, letter__mode="none", ai__enabled=False) as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("письмо: режим «без письма»", mock.sent and mock.sent[0]["letter"] == "", mock.sent)

    # #19: просьба «не упоминать компанию и вакансию» — в поле «Что ещё знать о вас» и в своём промпте. Макет
    # нейросети не слушается и называет их (как qwen3:8b в issue), а программа должна это убрать до отправки
    rule = ("ОБЯЗАТЕЛЬНЫЕ ПРАВИЛА ДЛЯ СОПРОВОДИТЕЛЬНОГО ПИСЬМА: НИКОГДА НЕ ПИШИ НАЗВАНИЕ ВАКАНСИИ В ПИСЬМЕ, пиши как живой "
            "человек, не нужно упоминать компанию и вакансию в письме.")
    mock = MockHh(pages=pages())
    with session(mock) as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        letter = mock.sent[0]["letter"] if mock.sent else ""
        check("#19 без просьбы: вакансия и компания названы", "Заря" in letter and "Инженер данных" in letter, letter)
    for label, overrides in (("контекст", {"ai__context": rule}), ("свой промпт", {"letter__ai_prompt": rule})):
        mock = MockHh(pages=pages())
        with session(mock, **overrides) as root:
            run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
            asked = LLM.asked("Ты пишешь сопроводительное")
            letter = mock.sent[0]["letter"] if mock.sent else ""
            check(f"#19 {label}: просьба дошла до нейросети", asked and "НИКОГДА НЕ ПИШИ" in asked[0])
            check(f"#19 {label}: в отправленном письме нет вакансии и компании",
                  letter.startswith(FakeLlm.LETTER) and "Заря" not in letter and "Инженер" not in letter
                  and "ваканси" not in letter.lower(), letter)


def part_dry_run() -> None:
    mock = MockHh()
    with session(mock) as root:
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(dry_run=True), root, stats, log_of(root))
        check("пробный прогон: ничего не отправлено", code == EXIT_OK and not mock.sent, mock.sent)
        check("пробный прогон: вакансии найдены", stats.dry_run >= 8, stats.dry_run)
        check("пробный прогон: память не записана", not (root / "data" / "state.json").exists()
              or '"101"' not in (root / "data" / "state.json").read_text(encoding="utf-8"))


def part_hide() -> None:
    """[filters] hide_unwanted: отсеянные фильтрами вакансии скрываются на hh («глаз» → «Скрыть эту вакансию»),
    остальные — как обычно. В пробном прогоне ничего не скрывается."""
    def pages() -> list[list[dict]]:
        return [[vacancy(601, "Python-разработчик", "modal"), vacancy(602, "Преподаватель Python", "modal"),
                 vacancy(603, "Junior Python-разработчик", "modal"), vacancy(604, "Бэкенд-разработчик", "modal",
                                                                             company="Сбер Технологии")]]

    settings = {"filters__hide_unwanted": True, "filters__levels": ["middle", "senior"],
                "filters__exclude_company_words": ["сбер"]}
    mock = MockHh(pages=pages())
    with session(mock, **settings) as root:
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(dry_run=True), root, stats, log_of(root))
        check("скрытие: пробный прогон ничего не скрывает", code == EXIT_OK and not mock.hidden, mock.hidden)
    mock = MockHh(pages=pages())
    with session(mock, **settings) as root:
        log_path = log_of(root)
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        check("скрытие: запуск без ошибок", code == EXIT_OK, f"код {code}")
        check("скрытие: слово в названии, уровень, компания", sorted(mock.hidden) == ["602", "603", "604"], mock.hidden)
        check("скрытие: подходящая — отклик, не скрыта", len(by_id(mock.sent, "601")) == 1 and "601" not in mock.hidden)
        check("скрытие: счётчик в итогах", stats.hidden == 3 and "скрыто на hh: 3" in text_of(log_path), stats.hidden)
    mock = MockHh(pages=pages())
    with session(mock, filters__levels=["middle", "senior"]) as root:
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_of(root))
        check("скрытие: выключено — только пропуск", not mock.hidden, mock.hidden)


def part_failures() -> None:
    # лимит hh: останавливаемся сразу и больше не кликаем
    mock = MockHh(pages=[[vacancy(501, "Первая", "modal"), vacancy(502, "Лимит", "limit"), vacancy(503, "Лишняя", "modal")]])
    with session(mock) as root:
        log_path = log_of(root)
        run_responses(cfg_of(root), RunOptions(), root, Stats(), log_path)
        check("лимит hh: дальше не идём", [r["id"] for r in mock.sent] == ["501"], mock.sent)
        check("лимит hh: в журнале понятно", "лимит откликов исчерпан" in text_of(log_path))

    # сессия истекла посреди работы
    mock = MockHh(pages=[[vacancy(511, "Первая", "modal"), vacancy(512, "Вторая", "modal")]])
    mock.expire_after_sent = 1
    with session(mock) as root:
        log_path = log_of(root)
        code = run_responses(cfg_of(root), RunOptions(), root, Stats(), log_path)
        check("сессия истекла: остановка с ошибкой", code == EXIT_FATAL, code)
        check("сессия истекла: в журнале понятно", "сессия hh истекла" in text_of(log_path))

    # нейросеть недоступна: письма из неё — фатально, понятное сообщение
    mock = MockHh(pages=[[vacancy(521, "Письмо", "modal")]])
    with session(mock, ai__base_url="http://127.0.0.1:9/v1", ai__timeout=2.0) as root:
        log_path = log_of(root)
        stats = Stats()
        run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        check("нейросеть молчит: письмо не отправлено", not mock.sent, mock.sent)
        check("нейросеть молчит: в журнале понятно", "нейросеть не написала письмо" in text_of(log_path))

    # лимит этого запуска
    mock = MockHh(pages=[[vacancy(531, "Первая", "modal"), vacancy(532, "Вторая", "modal")]])
    with session(mock) as root:
        run_responses(cfg_of(root), RunOptions(limit=1), root, Stats(), log_of(root))
        check("лимит запуска: один отклик", len(mock.sent) == 1, mock.sent)

    # не вошли: без окна программа не ждёт входа, а объясняет
    mock = MockHh()
    mock.role = "anonymous"
    with session(mock) as root:
        log_path = log_of(root)
        code = run_responses(cfg_of(root), RunOptions(), root, Stats(), log_path)
        check("нет входа: без окна — ошибка, а не ожидание", code == EXIT_FATAL and "вход не выполнен" in text_of(log_path), code)


def part_chats() -> None:
    mock = MockHh()
    with session(mock, ai__documents_ready=True) as root:
        log_path = log_of(root, "chats")
        stats = ChatStats()
        code = run_chats(cfg_of(root), False, root, stats, log_path)
        log = text_of(log_path)
        sent = {}
        for record in mock.chat_sent:
            sent.setdefault(record["chat"], []).append(record)
        check("чаты: запуск без ошибки", code == EXIT_OK and stats.failed == 0, f"код {code}, ошибок {stats.failed}")
        check("чаты: отказ прочитан", stats.opened == 1, stats.opened)
        check("чаты: в отказ ничего не пишем", "1" not in sent)
        robot = [r["text"] for r in sent.get("2", [])]
        check("чаты: анкета робота — город из профиля", robot[:1] == ["Живу в городе Москва."], robot)
        check("чаты: анкета робота — документы по галочке", robot[1:2] == ["Да, готов предоставить документы по запросу."], robot)
        check("чаты: «созвониться» остаётся вам", "3" not in sent, sent.get("3"))
        check("чаты: паспорт остаётся вам", "4" not in sent, sent.get("4"))
        check("чаты: кнопка «Да, готов» нажата", [r["kind"] for r in sent.get("5", [])] == ["button"]
              and sent["5"][0]["text"] == "Да, готов", sent.get("5"))
        waiting = "\n".join(stats.other_unread)
        check("чаты: ждут вашего ответа", "Приглашение" in waiting and "Паспорт" in waiting, waiting)
        check("чаты: ответы записаны", (root / "data" / "chat_answers.jsonl").exists())
        check("чаты: наружу не ушло ни одного запроса", not mock.outside, mock.outside[:3])
        check("чаты: журнал", "ИИ ответил на анкеты" in log)

    mock = MockHh()
    with session(mock) as root:
        stats = ChatStats()
        run_chats(cfg_of(root), True, root, stats, log_of(root, "chats"))
        check("чаты «только показать»: ничего не отправлено", not mock.chat_sent, mock.chat_sent)

    mock = MockHh()
    with session(mock, chats__mode="rejections") as root:
        stats = ChatStats()
        run_chats(cfg_of(root), False, root, stats, log_of(root, "chats"))
        check("чаты «только отказы»: другие не тронуты", not mock.chat_sent and stats.opened == 1, mock.chat_sent)
        check("чаты «только отказы»: нейросеть не нужна", not LLM.requests)

    mock = MockHh(chats=[MockChat("7", "Документы", "Компания", ["Готовы ли вы предоставить выписку из ЭТК?"])])
    with session(mock) as root:
        stats = ChatStats()
        run_chats(cfg_of(root), False, root, stats, log_of(root, "chats"))
        check("чаты: документы без разрешения остаются вам", not mock.chat_sent and "Документы" in "\n".join(stats.other_unread),
              mock.chat_sent)


def part_resume() -> None:
    mock = MockHh()
    with session(mock) as root:
        code = fetch_resume(cfg_of(root), root, log_of(root, "resume"))
        text = (root / "data" / "resume.txt").read_text(encoding="utf-8")
        check("«Загрузить резюме»: без ошибки", code == EXIT_OK, code)
        check("«Загрузить резюме»: текст и город", "Проживает: Москва" in text and "FastAPI" in text, text[:100])

    # поиск по запросу без ссылки на резюме: резюме берётся из «Мои резюме»
    mock = MockHh()
    with session(mock, search__mode="query", search__query="python") as root:
        path = root / "config.toml"
        path.write_text(path.read_text(encoding="utf-8").replace(f"?resume={RESUME_ID}&from=resumelist", ""), encoding="utf-8")
        code = fetch_resume(cfg_of(root), root, log_of(root, "resume"))
        text = (root / "data" / "resume.txt").read_text(encoding="utf-8") if (root / "data" / "resume.txt").exists() else ""
        check("без ссылки на резюме: берётся первое из списка", code == EXIT_OK and "FastAPI" in text, text[:100])


def part_background() -> None:
    mock = MockHh()
    with session(mock, raising__enabled=True) as root:
        result: dict = {}
        code = run_background(cfg_of(root), root, log_of(root, "raise"), result, tasks=["raise"], force_raise=True)
        outcome = result.get("raise")
        check("подъём резюме: запрос ушёл", code == EXIT_OK and mock.touches, f"код {code}, {mock.touches}")
        check("подъём резюме: итог", outcome is not None and outcome.raised, outcome)
        check("подъём резюме: срок записан", (root / "data" / "raising.json").exists())

    mock = MockHh()
    mock.touch_status = 409
    with session(mock, raising__enabled=True) as root:
        result = {}
        run_background(cfg_of(root), root, log_of(root, "raise"), result, tasks=["raise"], force_raise=True)
        outcome = result.get("raise")
        check("подъём резюме: «рано» — не ошибка", outcome is not None and outcome.early and not outcome.failed, outcome)

    mock = MockHh(chats=[MockChat("9", "Приглашение", "Компания", ["Приглашение на собеседование"])])
    mock.chats[0].unread = True
    with session(mock, watch__invitations=True) as root:
        result = {}
        code = run_background(cfg_of(root), root, log_of(root, "watch"), result, tasks=["invitations"])
        check("фоновая проверка: приглашение без открытия чата", code == EXIT_OK and "invitations" in result and not mock.chat_sent,
              result)


def part_market() -> None:
    mock = MockHh()
    with session(mock) as root:
        result: dict = {}
        code = run_market(cfg_of(root), root, log_of(root, "market"), "python", result)
        check("проверка рынка: без откликов", code == EXIT_OK and not mock.sent, f"код {code}")
        check("проверка рынка: вакансии записаны", result.get("seen", 0) >= 10, result)
        from hh_auto.analysis import market, report, resume

        profile = resume.parse("Python-разработчик\nОпыт работы: 3 года\nНавыки\nPython\nPostgreSQL\n")
        built = report.build(profile, market.MarketStore(root).vacancies())
        check("анализ резюме: отчёт построен", built.score >= 0 and report.to_text(built), built.score)


def part_captcha() -> None:
    """Капча на «Откликнуться»: человек решил её, hh сам дослал отклик и спрятал вакансию из выдачи. Отклик
    засчитан, а дальше отклики идут сериями с перерывами. Последней частью: после капчи паузы до 20 минут длиннее."""
    import json

    import hh_auto.app as app
    from dataclasses import replace
    from hh_auto.web import browser

    mock = MockHh(pages=[[vacancy(301, "Python с капчей", "captcha"), vacancy(302, "Python после капчи", "modal"),
                          vacancy(303, "Ещё Python", "modal"), vacancy(304, "И ещё Python", "modal")]])
    mock.hide_responded = True
    breather, browser.BREATHER = browser.BREATHER, (0, 0)
    with session(mock, limits__captcha_rest=0.01) as root:
        mocked = app.launch

        def launch(pw, cfg):  # браузер без окна, но капчу «решает человек» (окно для неё не нужно)
            context = mocked(pw, cfg)
            browser._cfg = replace(cfg, browser=replace(cfg.browser, headless=False))
            return context

        app.launch = launch
        try:
            stats = Stats()
            log_path = log_of(root)
            code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        finally:
            app.launch, browser.BREATHER = mocked, breather
        log = text_of(log_path)
        check("капча: запуск без ошибки", code == EXIT_OK, f"код {code}")
        check("капча: отклик ушёл один раз", len(by_id(mock.sent, "301")) == 1, mock.sent)
        check("капча: отклик после капчи засчитан", "hh принял его после капчи" in log and stats.applied == 4,
              f"отправлено {stats.applied}")
        state = json.loads((root / "data" / "state.json").read_text(encoding="utf-8"))
        check("капча: отклик в памяти", "301" in state.get("applied", {}), list(state.get("applied", {})))
        pacing = json.loads((root / "data" / "pacing.json").read_text(encoding="utf-8"))
        check("капча: серия запомнена", pacing.get("series") == 2, pacing)
        check("капча: перерывы после капчи и после серии",
              "перерыв" in log and "после капчи" in log and "после серии из 2 откл." in log)


class FakeBot:
    """Telegram для проверки: запоминает, что прислал бот, и «отвечает» по сценарию — по ответу на каждую
    картинку. Сообщение из чужого чата программа принимать не должна."""

    def __init__(self, chat: str, replies: list[str]):
        import threading

        self.chat, self.replies = chat, list(replies)
        self.photos: list[tuple[bytes, str]] = []
        self.texts: list[str] = []
        self.answered = 0
        self.update = 100
        self.lock = threading.Lock()

    def __call__(self, token, method, params=None, files=None, timeout=20):
        params = params or {}
        with self.lock:
            if method == "sendPhoto":
                self.photos.append((files["photo"][1], params.get("caption", "")))
                return {}
            if method == "sendMessage":
                self.texts.append(params.get("text", ""))
                return {}
            if method == "getUpdates" and str(params.get("offset")) == "-1":  # «пропустить старое»
                return [self._message(self.chat, "старое сообщение")]
            if method == "getUpdates" and self.answered < len(self.photos) and self.answered < len(self.replies):
                reply = self.replies[self.answered]
                self.answered += 1
                return [self._message("999", reply), self._message(self.chat, reply)]
        time.sleep(0.2)  # «long polling»: новых сообщений нет
        return []

    def _message(self, chat: str, text: str) -> dict:
        self.update += 1
        return {"update_id": self.update, "message": {"chat": {"id": int(chat)}, "text": text}}


def part_captcha_telegram() -> None:
    """Капча в Telegram без окна браузера (headless): бот прислал картинку, первый ответ неверный — пришла новая
    картинка, второй верный — программа ввела его, hh принял отклик. Ответ из чужого чата не принят.
    Ответ как у hh: два русских слова, заглавная, с телефона — в кавычках, с двойным пробелом и точкой;
    вводится нажатиями клавиш (keydown на каждую букву, и русскую тоже), а не вставкой."""
    import hh_auto.core.notify as notify
    import hh_auto.web.captcha as phone
    from hh_auto.web import browser

    mock = MockHh(pages=[[vacancy(311, "Python с капчей из Telegram", "captcha"), vacancy(312, "Ещё Python", "modal")]])
    mock.captcha_answer = "Вынесет путь 7k"
    bot = FakeBot("4242", ["неверно", "«Вынесет  путь 7k»."])
    real_call, real_telegram = phone.telegram_call, notify.telegram
    phone.telegram_call, notify.telegram = bot, lambda *_args: True  # и итоги запуска — не в настоящий Telegram
    breather, browser.BREATHER = browser.BREATHER, (0, 0)
    with session(mock, limits__captcha_rest=0, notify__telegram=True, notify__telegram_token="123:fake",
                 notify__telegram_chat_id="4242", notify__telegram_captcha=True) as root:
        try:
            stats = Stats()
            log_path = log_of(root)
            code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
            deadline = time.monotonic() + 10  # «✓ Капча пройдена» уходит из потока бота
            while time.monotonic() < deadline and not any("пройдена" in t for t in bot.texts):
                time.sleep(0.2)
        finally:
            phone.telegram_call, notify.telegram, browser.BREATHER = real_call, real_telegram, breather
            browser._captchas.clear()  # «после капчи паузы длиннее» — не для следующих частей
            if phone._relay is not None:
                phone._relay.retire()
                phone._relay = None
        log = text_of(log_path)
        check("капча в Telegram: запуск без ошибки", code == EXIT_OK, f"код {code}")
        check("капча в Telegram: картинка пришла, после неверного ответа — ещё раз", len(bot.photos) == 2,
              [caption for _png, caption in bot.photos])
        check("капча в Telegram: картинка — PNG", all(png.startswith(b"\x89PNG") for png, _caption in bot.photos))
        check("капча в Telegram: в подписи — что делать", "Ответьте символами" in bot.photos[0][1] if bot.photos
              else False)
        check("капча в Telegram: ответы введены в форму, чужой чат и старое — нет",
              mock.captcha_tries == ["неверно", "Вынесет путь 7k"], mock.captcha_tries)
        check("капча в Telegram: введено нажатиями клавиш, по букве", mock.captcha_keys == mock.captcha_tries,
              mock.captcha_keys)
        check("капча в Telegram: «не подошло» в логе", "ответ из Telegram не подошёл" in log)
        check("капча в Telegram: бот сообщил, что капча пройдена", any("Капча пройдена" in t for t in bot.texts),
              bot.texts)
        check("капча в Telegram: отклик ушёл один раз", len(by_id(mock.sent, "311")) == 1, mock.sent)
        check("капча в Telegram: оба отклика засчитаны", stats.applied == 2, f"отправлено {stats.applied}")


def _resume(code: str, title: str, marker: str) -> MockResume:
    return MockResume(code * 19, title, RESUME_TEXT.replace("Python-разработчик\n", f"{title}\nМаркер: {marker}\n", 1))


AI_CV = _resume("a1", "AI/LLM-инженер · ML-инженер (LLM/RAG) · Python Backend (AI)", "резюме ИИ")
PY_CV = _resume("b2", "Python-разработчик (Backend, LLM / AI-агенты, Data)", "резюме Python")
SA_CV = _resume("c3", "Системный аналитик", "резюме аналитика")
MARKERS = {AI_CV.id: "резюме ИИ", PY_CV.id: "резюме Python", SA_CV.id: "резюме аналитика"}


def part_resumes() -> None:
    """Несколько резюме ([resumes]): резюме под вакансию по словам в названии, выбор в шторке «Резюме для отклика»
    (в окне отклика и на странице вопросов), письмо и анкета — по тексту выбранного резюме, чат — по резюме отклика."""
    pages = [[
        vacancy(301, "Python AI Engineer", "modal"),  # ai и python — решает нейросеть: резюме ИИ (оно и выбрано)
        vacancy(302, "Python Backend Developer", "modal"),  # только Python — переключить
        vacancy(303, "System Analyst", "optional"),  # аналитик; шторка сама не закрывается
        vacancy(304, "Бизнес-аналитик", "questions", questions=[{"kind": "text", "text": CITY}]),
        vacancy(305, "Менеджер проектов", "modal"),  # ни одного слова, нейросеть не ответила — по умолчанию
        vacancy(306, "Python-разработчик", "quick"),  # hh откликнулся сразу — резюме не выбрать
        vacancy(307, "Аналитик данных", "modal"),  # резюме аналитика скрыто от этого работодателя
    ]]
    mock = MockHh(pages=pages, resumes=[AI_CV, PY_CV, SA_CV],
                  chats=[MockChat("9", "System Analyst", "Компания 303", [CITY],
                                  script=["Спасибо за ответы! Анкета завершена, работодатель свяжется с вами."])])
    mock.resume_list = "sheet"  # узкое окно: шторка (выпадающий список — в part_resume_switch)
    mock.sheet_stays = {SA_CV.id}
    mock.hidden_resumes = {f"307:{SA_CV.id}"}
    rules = ("AI/LLM-инженер: ai, ml, llm, ии\nPython-разработчик: python, backend, бэкенд\n"
             "Системный аналитик: аналитик, analyst")
    with session(mock, resumes__enabled=True, resumes__rules=rules, resumes__default="Python-разработчик") as root:
        log_path = log_of(root)
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        log = text_of(log_path)
        check("резюме: запуск без ошибки", code == EXIT_OK, f"код {code}")
        check("резюме: наружу не ушло ни одного запроса", not mock.outside, mock.outside[:3])
        sent = {r["id"]: r for r in mock.sent if r.get("flow") != "quick_letter"}
        for vid, cv, what in (("301", AI_CV, "Python AI Engineer — ИИ (нейросеть из двух)"),
                              ("302", PY_CV, "Python Backend Developer — Python (переключено)"),
                              ("303", SA_CV, "System Analyst — аналитик (шторку закрыли сами)"),
                              ("304", SA_CV, "Бизнес-аналитик — аналитик на странице вопросов"),
                              ("305", PY_CV, "ни одного слова — резюме по умолчанию")):
            check(f"резюме: {what}", vid in sent and sent[vid].get("resume") == cv.id, sent.get(vid))
        check("резюме: быстрый отклик — hh взял своё", sent.get("306", {}).get("resume") == AI_CV.id, sent.get("306"))
        check("резюме: скрытое резюме — пропуск", "307" not in sent, sent.get("307"))
        letters = {vid: [t for t in LLM.asked("Ты пишешь сопроводительное") if f"ищет: {title}." in t]
                   for vid, title in (("302", "Python Backend Developer"), ("303", "System Analyst"),
                                      ("305", "Менеджер проектов"))}
        for vid, cv in (("302", PY_CV), ("303", SA_CV), ("305", PY_CV)):
            texts = letters[vid]
            check(f"резюме: письмо {vid} — по тексту своего резюме",
                  len(texts) == 1 and all((m in texts[0]) == (rid == cv.id) for rid, m in MARKERS.items()),
                  [m for m in MARKERS.values() if texts and m in texts[0]])
        form = [t for t in LLM.asked("Ты отвечаешь за соискателя") if "Бизнес-аналитик" in t]
        check("резюме: анкета — по резюме аналитика", form and all("резюме аналитика" in t and "резюме ИИ" not in t
                                                                    for t in form), len(form))
        picks = LLM.asked("Ты помогаешь соискателю выбрать")
        check("резюме: нейросеть спрошена только при сомнении (301, 305)",
              len(picks) == 2 and "Python AI Engineer" in picks[0] and "Менеджер проектов" in picks[1],
              [t.split("Название: ")[1].split("\n")[0] for t in picks])
        for line in ("ваши резюме на hh (3)", "«Системный аналитик» ← аналитик, analyst",
                     "по умолчанию (в названии нет слов из правил): «Python-разработчик",
                     "резюме: «AI/LLM-инженер · ML-инженер (LLM/RAG) · Python Backend (AI)» — по словам подошли 2 "
                     "резюме, нейросеть выбрала: вакансия про ИИ",
                     "резюме: «Системный аналитик» — в названии «analyst»", "резюме: «Системный аналитик» — в названии «аналитик»",
                     "✓ это и есть подобранное резюме", "выбираю подобранное под вакансию: «Python-разработчик",
                     "в выпадающем списке hh резюме: 3", "✓ резюме выбрано: «Системный аналитик»",
                     "нейросеть не выбрала резюме", "резюме: «Python-разработчик (Backend, LLM / AI-агенты, Data)» — по умолчанию",
                     "hh отправил отклик сразу, без окна", "ИИ пишет письмо по резюме «Системный аналитик»",
                     "hh требует сделать резюме видимым всем работодателям (резюме «Системный аналитик»)", "по резюме:"):
            check(f"резюме: в журнале «{line[:60]}»", line in log)
        records = {r["id"]: r for r in ResultsBook(root).records()}
        check("резюме: в журнале откликов — какое резюме", records.get("302", {}).get("resume") == PY_CV.title
              and records.get("306", {}).get("resume_checked") is False, records.get("302"))
        state = json.loads((root / "data" / "state.json").read_text(encoding="utf-8"))
        check("резюме: state.json помнит резюме отклика", state["applied"].get("303", {}).get("resume") == SA_CV.id,
              state["applied"].get("303"))
        check("резюме: список и тексты сохранены", len(json.loads((root / "data" / "resumes.json").read_text(
            encoding="utf-8"))) == 3 and all((root / "data" / "resumes" / f"{cv.id}.txt").exists()
                                             for cv in (AI_CV, PY_CV, SA_CV)))
        from openpyxl import load_workbook

        sheet = load_workbook(root / "logs" / "responses.xlsx", read_only=True)["Откликнулся"]
        header = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
        check("резюме: колонка «Резюме» в Excel", "Резюме" in header, header)

        LLM.requests.clear()
        chat_log = log_of(root, "chats")
        run_chats(cfg_of(root), False, root, ChatStats(), chat_log)
        chat = [t for t in LLM.asked("Ты помогаешь соискателю на hh.ru")]
        check("резюме: чат вакансии — по резюме, с которым откликались",
              chat and all("резюме аналитика" in t and "резюме ИИ" not in t for t in chat), len(chat))
        check("резюме: в журнале чатов — резюме для ответов",
              "резюме для ответов: «Системный аналитик» — с ним откликались" in text_of(chat_log))


def part_resume_switch() -> None:
    """Подбор резюме выключен, поиск открыт по резюме Python, а hh подставляет в окно отклика резюме ИИ: программа
    открывает выпадающий список и выбирает резюме из ссылки — в окне и на странице вопросов. Резюме одно, а в окне
    другое название (выбрать не из чего) — откликается, а не пропускает."""
    pages = [[vacancy(311, "Backend-разработчик", "modal"),
              vacancy(312, "Разработчик с анкетой", "questions", questions=[{"kind": "text", "text": CITY}])]]
    mock = MockHh(pages=pages, resumes=[AI_CV, PY_CV, SA_CV])  # выпадающий список, как на широком окне hh
    url = f"https://hh.ru/search/vacancy?resume={PY_CV.id}&from=resumelist"
    with session(mock, search_url=url) as root:
        log_path = log_of(root)
        stats = Stats()
        code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        log = text_of(log_path)
        sent = {r["id"]: r for r in mock.sent}
        check("смена резюме: запуск без ошибки", code == EXIT_OK and stats.applied == 2,
              f"код {code}, отправлено {stats.applied}, {dict(stats.skipped)}")
        check("смена резюме: в окне отклика — резюме из ссылки", sent.get("311", {}).get("resume") == PY_CV.id,
              sent.get("311"))
        check("смена резюме: на странице вопросов — тоже", sent.get("312", {}).get("resume") == PY_CV.id, sent.get("312"))
        for line in ("в окне не то резюме — выбираю из ссылки на резюме / ссылки поиска", "в выпадающем списке hh резюме: 3",
                     f"✓ резюме выбрано: «{PY_CV.title}»"):
            check(f"смена резюме: в журнале «{line[:60]}»", line in log)
        saved = json.loads((root / "data" / "resumes.json").read_text(encoding="utf-8"))
        check("смена резюме: список из окна hh сохранён", [r["id"] for r in saved] == [AI_CV.id, PY_CV.id, SA_CV.id],
              saved)
        check("смена резюме: скрытая копия списка не мешает", "его нет в выпадающем списке" not in log)

    mock = MockHh(pages=[[vacancy(321, "Python-разработчик", "modal")]])
    mock.shown_title = "Совсем другое резюме"
    with session(mock) as root:
        log_path = log_of(root)
        stats = Stats()
        run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        check("одно резюме: без списка — отклик, а не пропуск", stats.applied == 1 and len(mock.sent) == 1,
              f"отправлено {stats.applied}, {dict(stats.skipped)}")
        check("одно резюме: в журнале — списка нет", "выпадающего списка резюме в окне нет" in text_of(log_path))


def part_resume_guards() -> None:
    """Из #31: выбор резюме можно выключить (тогда решает skip_on_resume_mismatch), прямо перед «Откликнуться»
    резюме сверяется ещё раз (hh сбрасывал выбор, пока писалось письмо), капча вместо списка резюме — обычная капча:
    человек решает, вакансия заново."""
    import hh_auto.app as app
    from dataclasses import replace
    from hh_auto.web import browser

    url = f"https://hh.ru/search/vacancy?resume={PY_CV.id}&from=resumelist"
    for skip, vid, expected, what in ((True, "331", None, "пропуск"), (False, "332", AI_CV.id, "отклик с резюме hh")):
        mock = MockHh(pages=[[vacancy(int(vid), "Backend-разработчик", "modal")]], resumes=[AI_CV, PY_CV])
        with session(mock, search_url=url, auto_select_resume=False, skip_on_resume_mismatch=skip) as root:
            log_path = log_of(root)
            stats = Stats()
            run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
            sent = by_id(mock.sent, vid)
            check(f"выбор резюме выключен: {what}", [r.get("resume") for r in sent] == ([expected] if expected else []),
                  sent)
            check(f"выбор резюме выключен: в журнале ({what})", "выбирать его в окне выключено" in text_of(log_path))

    mock = MockHh(pages=[[vacancy(333, "Резюме сбросится с письмом", "modal"),
                          vacancy(334, "Капча вместо списка резюме", "modal")]], resumes=[AI_CV, PY_CV])
    mock.resume_reverts = {"333"}
    mock.captcha_on_resume = {"334"}
    mock.captcha_ms = 1500
    breather, browser.BREATHER = browser.BREATHER, (0, 0)
    with session(mock, search_url=url, limits__captcha_rest=0.01) as root:
        mocked = app.launch

        def launch(pw, cfg):  # браузер без окна, но капчу «решает человек» (окно для неё не нужно)
            context = mocked(pw, cfg)
            browser._cfg = replace(cfg, browser=replace(cfg.browser, headless=False))
            return context

        app.launch = launch
        try:
            log_path = log_of(root)
            stats = Stats()
            code = run_responses(cfg_of(root), RunOptions(), root, stats, log_path)
        finally:
            app.launch, browser.BREATHER = mocked, breather
            browser._captchas.clear()  # «после капчи паузы длиннее» — не для следующих частей
        log = text_of(log_path)
        check("перед отправкой: запуск без ошибки", code == EXIT_OK and not stats.failed, f"код {code}, {stats.failed}")
        check("перед отправкой: hh сбросил резюме — не отправлено", not by_id(mock.sent, "333"), by_id(mock.sent, "333"))
        check("перед отправкой: причина в итогах", stats.skipped.get("перед «Откликнуться» в окне оказалось другое резюме")
              == 1, dict(stats.skipped))
        check("перед отправкой: в журнале", "hh сбросил выбор" in log)
        captcha = by_id(mock.sent, "334")
        check("капча при выборе резюме: отклик после капчи с нужным резюме",
              [r.get("resume") for r in captcha] == [PY_CV.id], captcha)
        check("капча при выборе резюме: в журнале", "hh.ru показал капчу" in log and "повторяю отклик" in log)


PARTS = {"responses": part_responses, "documents": part_documents, "letters": part_letters, "dry_run": part_dry_run,
         "hide": part_hide, "failures": part_failures, "chats": part_chats, "resume": part_resume, "background": part_background,
         "market": part_market, "captcha_telegram": part_captcha_telegram, "captcha": part_captcha,
         "resumes": part_resumes, "resume_switch": part_resume_switch, "resume_guards": part_resume_guards}


def main() -> int:
    wanted = sys.argv[1:] or list(PARTS)
    started = time.monotonic()
    for name in wanted:
        print(f"--- {name}", flush=True)
        try:
            PARTS[name]()
        except Exception as e:  # чтобы одна упавшая часть не прятала остальные
            import traceback

            check(f"{name}: часть упала", False, f"{type(e).__name__}: {e}")
            traceback.print_exc()
    bad = [line for line in results if line.startswith("BAD")]
    print(f"\nИтог: {len(results) - len(bad)} ok, {len(bad)} BAD за {time.monotonic() - started:.0f} с")
    LLM.close()
    os._exit(1 if bad else 0)  # браузеры уже закрыты: не ждём потоки логов


if __name__ == "__main__":
    main()
