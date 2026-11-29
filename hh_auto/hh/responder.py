"""Шаг 3: отклик на одну вакансию со всеми вариантами поведения hh.

После нажатия «Откликнуться» в карточке hh реагирует одним из способов:
  • окно отклика с полем «Сопроводительное письмо»  → «Сгенерировать» → «Откликнуться»;
  • отклик уходит сразу и появляется «Ваш отклик отправлен работодателю»
    → «Приложить письмо» → окно «Сопроводительное письмо» → «Сгенерировать» → «Отправить»;
  • предупреждение «вакансия в другом регионе/стране» → соглашаемся, если не нужен
    переезд, иначе отказываемся;
  • отдельное окно/страница (тесты, вопросы работодателя) → вакансию пропускаем.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Locator, Page
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from ..core import control
from ..web import selectors as S
from ..web.auth import hh_role, is_auth_url
from ..web.browser import CaptchaShown, FatalError, captcha_shown, open_url, wait_captcha
from ..ai.client import SENSITIVE, AiClient, AiError, FormAnswer, FormQuestion
from ..core.config import Config
from ..core.logger import log
from .resumes import Choice, MyResume, ResumePicker, saved_list, save_list, short
from .search import Vacancy, fetch_vacancy_text, wait_all_cards

LIMIT_TEXT = re.compile(r"не более \d+ откликов|лимит откликов|исчерпали лимит", re.I)
SEND_BUTTON_TEXT = re.compile(r"^\s*(Отправить|Откликнуться)\s*$", re.I)
CLOSE_BUTTON_TEXT = re.compile(r"^\s*(Закрыть|Отменить|Отмена)\s*$", re.I)
SAVE_BUTTON_TEXT = re.compile(r"^\s*(Сохранить|Готово|Применить|Отправить|Добавить)\s*$", re.I)
# Необязательное письмо в окне отклика hh прячет за кнопкой «Добавить сопроводительное» (бывает и «Приложить письмо»)
ADD_LETTER_TEXT = re.compile(r"(добавить|приложить)\s+(сопроводительн\w*|письмо)", re.I)
CLOSE_BUTTON_TEXT = re.compile(r"^\s*(Закрыть|Отмена|Отменить)\s*$", re.I)
# Ошибки, которые hh пишет прямо в окне отклика/письма (тексты из переводов hh)
SUBMIT_ERROR_TEXT = re.compile(
    r"Отклик уже просмотрен работодателем|требуется ответить на вопросы теста|Произошла ошибка"
    r"|Превышен лимит символов|Недопустимое сообщение|Не отправилось|сайт перегружен"
    r"|не более \d+ откликов",
    re.I,
)
VIEWED_TEXT = "просмотрен работодателем"
RESPONDED_TEXT = re.compile(r"Вы откликнулись|Резюме доставлено|Отклик отправлен", re.I)
LETTER_SETTLE_SECONDS = 2.5  # текст письма не меняется столько секунд → генерация закончилась
NO_BUTTON = "в карточке нет кнопки «Откликнуться» (уже откликались?)"
MOVED = "hh пересортировал выдачу, вакансия ушла на другую страницу — вернусь к ней в следующий раз"
CAPTCHA_ATTEMPTS = 3  # капча на одной вакансии — повторяем отклик после неё, но не бесконечно
HIDDEN_RESUME = "hh требует сделать резюме видимым всем работодателям"
NO_RESUME_LIST = "в окне нет выпадающего списка резюме"
RESUME_CHANGED = "перед «Откликнуться» в окне оказалось другое резюме"  # hh сбросил выбор (#31)
# название резюме внутри списка «Резюме для отклика» (пункт выпадающего списка или карточка с переключателем),
# а не выбранное резюме в самом окне
_IN_RESUME_LIST = ("xpath=ancestor::*[@data-magritte-select-option or @role='option'"
                   " or (self::label and descendant::input[@type='radio'])]")
RESUME_LIST_WAIT = 6  # с: столько ждём список «Резюме для отклика» после щелчка по резюме

# «Резюме для отклика» на экране: {id, title, checked} по пунктам выпадающего списка (data-magritte-select-option,
# aria-selected) и по переключателям шторки (value — ID резюме: 16+ шестнадцатеричных знаков). Только видимые:
# в странице бывают скрытые копии списка. Название — resume-title вверх от переключателя
_RESUME_LIST_JS = """
(s) => {
  const shown = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0
    && getComputedStyle(el).visibility !== 'hidden'; };
  const titleIn = (box) => { const t = box && box.querySelector(s.title);
    return t ? t.innerText.replace(/\\s+/g, ' ').trim() : ''; };
  const found = new Map();
  for (const option of document.querySelectorAll(s.option)) {
    const id = option.getAttribute('data-magritte-select-option') || '';
    if (!id || found.has(id) || !shown(option)) continue;
    found.set(id, {id, title: titleIn(option),
      checked: option.getAttribute('aria-selected') === 'true' || !!option.querySelector('input:checked')});
  }
  for (const input of document.querySelectorAll('input[type="radio"]')) {
    const id = input.value || '';
    if (!/^[0-9a-f]{16,}$/i.test(id) || found.has(id)) continue;
    let box = input.parentElement;
    while (box && !box.querySelector(s.title)) box = box.parentElement;
    if (!box || !shown(box)) continue;
    found.set(id, {id, title: titleIn(box), checked: !!input.checked});
  }
  return [...found.values()];
}
"""


# Вопросы анкеты на странице отклика: текст, тип ответа и подписи вариантов
_FORM_JS = """
(s) => Array.from(document.querySelectorAll(s.block)).map((b, i) => {
  const clean = (t) => (t || '').replace(/\\s+/g, ' ').trim();
  const inputs = Array.from(b.querySelectorAll('input[type="radio"], input[type="checkbox"]'));
  const options = inputs.map((inp) => {
    const label = inp.closest('label') || (inp.id && b.querySelector('label[for="' + CSS.escape(inp.id) + '"]'));
    return clean((label && label.innerText) || inp.getAttribute('aria-label') || inp.value);
  });
  const hasText = !!b.querySelector('textarea, input[type="text"]');
  const kind = inputs.length ? (inputs[0].type === 'radio' ? 'single' : 'multi') : (hasText ? 'text' : 'unknown');
  return {index: i, text: clean(b.querySelector(s.question)?.innerText), kind, options};
})
"""
_FORM_KIND = {"text": "текст", "single": "один вариант", "multi": "несколько вариантов", "unknown": "?"}


class Status(str, Enum):
    APPLIED = "отклик отправлен"
    SKIPPED = "пропущена"
    FAILED = "ошибка"
    LIMIT = "лимит откликов"


@dataclass
class Result:
    status: Status
    reason: str = ""
    letter: bool = False
    remember: bool = False  # запомнить пропуск и не трогать вакансию в следующих запусках
    questions: list[str] | None = None  # вопросы работодателя, из-за которых пропустили (лист «Вопросы»)
    answers: list[tuple[str, str]] | None = None  # (вопрос, ответ) — если откликнулись с анкетой


class _Outcome(Enum):
    MODAL = "окно отклика"
    QUICK = "отклик отправлен сразу"
    NEW_WINDOW = "отдельное окно"
    NAVIGATED = "переход на отдельную страницу"
    QUESTIONS = "вопросы работодателя"
    RELOCATION = "предупреждение о другом регионе"
    LIMIT = "лимит откликов"
    NOTHING = "ничего не произошло"


GENERATE_GIVE_UP = 2  # столько раз подряд «Сгенерировать» не дал письма — больше в этом запуске не жмём


class Responder:
    def __init__(self, page: Page, cfg: Config, snapshots_dir: Path, resume_title: str | None,
                 ai: AiClient | None = None, resume_text: str = "", picker: ResumePicker | None = None,
                 root: Path | None = None):
        self.page = page
        self.cfg = cfg
        self.snapshots_dir = snapshots_dir
        self.resume_title = resume_title
        self.ai = ai  # нейросеть: письма ([letter] mode = ai) и, если [ai] enabled, анкеты работодателей
        self.form_ai = ai if cfg.ai.enabled else None
        self.resume_text = resume_text
        self.picker = picker  # несколько резюме ([resumes]): тексты и названия всех ваших резюме
        self.root = root  # папка данных: список резюме из окна hh — в data/resumes.json
        # без подбора — резюме из «Ссылки на резюме» или resume= в ссылке поиска: его и выбираем в окне отклика
        self.expected = (MyResume(cfg.resume_id or "", resume_title or "")
                         if picker is None and (cfg.resume_id or resume_title) else None)
        self.hh_resumes: list[MyResume] = []  # резюме из выпадающего списка «Резюме для отклика»
        self._list_seen: list | None = None  # тот же список в журнал подробно не пишем
        self._no_list = False  # резюме в окне — простая надпись, и списка по щелчку не было: дальше не щёлкаем
        self.choice: Choice | None = None  # резюме, подобранное под текущую вакансию
        self.used = None  # MyResume, с которым откликнулись на самом деле (hh мог не дать выбрать)
        self.resume_unchecked = False  # hh откликнулся сразу, без окна: какое резюме ушло, не проверить
        self.confirmed: MyResume | None = None  # резюме, которое в окне выбрано и сверено, — проверим перед отправкой
        self._search_url = ""
        self.captchas = 0  # сколько раз за запуск hh просил капчу
        self.generate_failures = 0  # сколько раз подряд «Сгенерировать» hh не дал письма
        self.letter_kind = "none"  # какое письмо ушло с последним откликом: hh, ai, template, fallback, none
        self.clicked = False  # на последней вакансии нажимали «Откликнуться» (а не ушли, ничего не тронув)

    def apply(self, vac: Vacancy, choice: Choice | None = None) -> Result:
        """Откликается на вакансию; непредвиденные исключения превращает в Result(FAILED).
        choice — резюме, подобранное под вакансию ([resumes]): его выбираем в окне отклика, по нему письмо и анкета.

        Капча вместо отклика — не ошибка: ждём, пока человек её решит, и повторяем ту же вакансию."""
        after_captcha = False
        self.letter_kind = "none"
        self.clicked = False
        self.choice = choice
        self.used = choice.resume if choice else None
        self.resume_unchecked = False
        for _ in range(CAPTCHA_ATTEMPTS):
            try:
                result = self._apply(vac)
            except CaptchaShown:
                self._wait_captcha()
                after_captcha = True
                continue
            except FatalError:
                raise
            except Exception as e:
                first_line = (str(e).splitlines() or [""])[0]
                log.error(f"  ✗ непредвиденная ошибка: {type(e).__name__}: {first_line}")
                log.debug("  трассировка:", exc_info=True)
                self._snapshot(vac.id, "error")
                self._close_dialogs()
                return Result(Status.FAILED, f"{type(e).__name__}: {first_line}")
            # Кнопки больше нет или карточка пропала из выдачи — обычно hh сам дослал отклик, когда капчу решили,
            # а отклики выдача «подходящих к резюме» прячет. Пропавшую карточку проверяем на странице вакансии:
            # без этого такие отклики не попадали ни в счёт, ни в память и hh упирался в суточный лимит раньше
            if after_captcha and result.status is Status.SKIPPED and (
                    result.reason == NO_BUTTON or (result.reason == MOVED and self._responded_on_page(vac))):
                log.success("  ✓ ОТКЛИК ОТПРАВЛЕН — hh принял его после капчи")
                return Result(Status.APPLIED, reason="отклик ушёл после капчи — письмо и ответы проверьте на hh")
            return result
        return Result(Status.FAILED, f"hh {CAPTCHA_ATTEMPTS} раза подряд просил капчу на этой вакансии")

    def _wait_captcha(self) -> None:
        """Капча посреди отклика: ждём человека, потом начинаем вакансию заново с чистой выдачи."""
        self.captchas += 1
        if not wait_captcha(self.page):
            log.info("  окно капчи закрылось само")
        if self.captchas == 1 and not self.cfg.limits.captcha_rest:
            log.info("  hh просит капчу, когда откликов много подряд. Если она будет появляться часто, включите "
                     "«Перерыв после капчи» («Лимиты и паузы») — отклики пойдут сериями с перерывами")
        self._close_dialogs()
        if self._search_url:
            open_url(self.page, self._search_url)  # свежие карточки: ушёл ли отклик
        log.info("  ↻ повторяю отклик на эту вакансию")

    def _responded_on_page(self, vac: Vacancy) -> bool:
        """На странице вакансии написано «Вы откликнулись». Назад к выдаче вернёт runner (back_to_results)."""
        log.info("  карточки в выдаче нет — смотрю на странице вакансии, ушёл ли отклик после капчи")
        try:
            open_url(self.page, vac.url, attempts=2)
            if captcha_shown(self.page):
                return False
            self.page.get_by_text(RESPONDED_TEXT).first.wait_for(state="visible", timeout=8_000)
            return True
        except PlaywrightError:
            log.info("  на странице вакансии отклика нет — вернусь к ней в следующий раз")
            return False

    def on_search_page(self) -> bool:
        return urlparse(self.page.url).path.startswith("/search/vacancy")

    def hide(self, vac: Vacancy) -> bool:
        """Скрыть вакансию на hh: «глаз» в карточке → «Скрыть эту вакансию». В выдаче она больше не появится
        (вернуть можно на hh, в списке скрытых). Не вышло — не беда: вакансия просто пропущена, как и раньше."""
        if not self.on_search_page() or captcha_shown(self.page):
            return False
        card = self._card(vac.id)
        try:
            button = card.locator(S.HIDE_BUTTON).first
            if card.count() == 0 or button.count() == 0:
                log.debug("  скрыть не получилось: в выдаче нет карточки или кнопки «Скрыть»")
                return False
            card.scroll_into_view_if_needed()
            self._pause()
            self.clicked = True
            button.click()
            item = self.page.locator(S.HIDE_VACANCY).filter(visible=True).first
            item.wait_for(state="visible", timeout=5_000)
            control.sleep(random.uniform(0.3, 0.8))
            item.click()
            item.wait_for(state="hidden", timeout=5_000)  # меню закрылось — hh принял
            return True
        except PlaywrightError as e:
            log.debug(f"  скрыть не получилось: {str(e).splitlines()[0]}")
            try:
                if self.page.locator(S.HIDE_VACANCY).filter(visible=True).count():
                    self.page.keyboard.press("Escape")  # меню осталось открытым — не мешать следующей вакансии
            except PlaywrightError:
                pass
            return False

    def back_to_results(self, url: str) -> None:
        """После вакансии убеждаемся, что мы всё ещё в выдаче и авторизованы."""
        if is_auth_url(self.page.url) or hh_role(self.page) == "anonymous":
            raise FatalError("сессия hh истекла (вы больше не авторизованы), перезапустите скрипт и войдите заново")
        if not self.on_search_page():
            log.info("  ↩ возвращаюсь на страницу выдачи")
            open_url(self.page, url)

    # --- сценарий отклика ---

    def _apply(self, vac: Vacancy) -> Result:
        if captcha_shown(self.page):  # капча уже на экране — сначала её решает человек
            raise CaptchaShown()
        self.used = self.choice.resume if self.choice else None  # повтор после капчи — выбираем заново
        self.resume_unchecked = False
        self.confirmed = None
        self._close_dialogs()  # хвосты от предыдущей вакансии
        card = self._card(vac.id)
        if card.count() == 0:  # выдачу только что открыли заново — hh догружает карточки не сразу
            try:
                self.page.locator(S.VACANCY_CARD).first.wait_for(timeout=15_000)
            except PlaywrightTimeout:
                pass
            wait_all_cards(self.page)
        if card.count() == 0:
            if self.page.locator(S.VACANCY_CARD).count():
                # Карточки на месте, нашей нет: после перезагрузки hh заново отсортировал «подходящие к резюме»,
                # и вакансия уехала на другую страницу. Не ошибка — попробуем её в следующем запуске.
                return Result(Status.SKIPPED, MOVED)
            self._snapshot(vac.id, "no-card")
            return Result(Status.FAILED, "на странице выдачи нет ни одной карточки вакансии")
        button = card.locator(S.RESPONSE_BUTTON).first
        if button.count() == 0 or "Откликнуться" not in button.inner_text():
            return Result(Status.SKIPPED, NO_BUTTON, remember=True)

        card.scroll_into_view_if_needed()
        self._pause()
        self._search_url = self.page.url
        informers_before = self.page.locator(S.LETTER_INFORMER).count()
        new_pages: list[Page] = []

        def on_new_page(new_page: Page) -> None:
            new_pages.append(new_page)

        self.page.context.on("page", on_new_page)
        try:
            log.info("  → нажимаю «Откликнуться» в карточке")
            self.clicked = True
            button.click()
            outcome = self._wait_click_outcome(card, informers_before, new_pages)
            log.info(f"  реакция hh: {outcome.value}")
            if outcome is _Outcome.RELOCATION:
                declined = self._handle_relocation(vac, card)
                if declined:
                    return declined
                outcome = self._wait_click_outcome(card, informers_before, new_pages)
                log.info(f"  реакция hh после подтверждения: {outcome.value}")
        finally:
            self.page.context.remove_listener("page", on_new_page)

        if outcome is _Outcome.MODAL:
            return self._handle_modal(vac, card)
        if outcome is _Outcome.QUICK:
            return self._handle_quick(vac, card)
        if outcome is _Outcome.LIMIT:
            return Result(Status.LIMIT, "hh сообщил о лимите откликов")
        if outcome is _Outcome.NEW_WINDOW:
            for new_page in new_pages:
                try:
                    new_page.wait_for_load_state("domcontentloaded", timeout=5_000)
                except PlaywrightError:
                    pass
                log.info(f"  закрываю отдельное окно: {new_page.url}")
                new_page.close()
            return Result(Status.SKIPPED, "открылось отдельное окно (пока не обрабатываем)", remember=True)
        if outcome in (_Outcome.NAVIGATED, _Outcome.QUESTIONS):
            return self._handle_questions(vac)
        if outcome is _Outcome.RELOCATION:
            self._snapshot(vac.id, "relocation-stuck")
            self._close_dialogs()
            return Result(Status.FAILED, "предупреждение о другом регионе не закрылось после подтверждения")

        self._snapshot(vac.id, "no-reaction")
        return Result(Status.FAILED, "после нажатия «Откликнуться» ничего не появилось")

    def _wait_click_outcome(
        self, card: Locator, informers_before: int, new_pages: list[Page], timeout: float = 15
    ) -> _Outcome:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if new_pages:
                return _Outcome.NEW_WINDOW
            if captcha_shown(self.page):  # окно «Пройдите капчу» вместо отклика
                raise CaptchaShown()
            if not self.on_search_page():
                return _Outcome.NAVIGATED
            try:
                # вопросы проверяем раньше окна: там такая же кнопка «Откликнуться»
                if self._questions_shown():
                    return _Outcome.QUESTIONS
                if self._visible(self.page.locator(S.MODAL_SUBMIT)):
                    return _Outcome.MODAL
                if self._visible(self.page.locator(S.RELOCATION_CONFIRM)):
                    return _Outcome.RELOCATION
                if (
                    card.locator(S.LETTER_INFORMER).count()
                    or self.page.locator(S.LETTER_INFORMER).count() > informers_before
                ):
                    return _Outcome.QUICK
                if self._limit_reached():
                    return _Outcome.LIMIT
            except PlaywrightError:
                pass  # страница перерисовывается — проверим на следующей итерации
            control.sleep(0.3)
        return _Outcome.NOTHING

    def _handle_relocation(self, vac: Vacancy, card: Locator) -> Result | None:
        """Предупреждение «вакансия в другом регионе/стране»: соглашаемся, если не нужен переезд.

        Возвращает Result, если отказались, или None, если подтвердили и отклик продолжается.
        """
        confirm = self.page.locator(S.RELOCATION_CONFIRM).filter(visible=True).first
        dialog = self.page.locator(S.DIALOG).filter(has=self.page.locator(S.RELOCATION_CONFIRM))
        warning = " ".join((dialog.last if dialog.count() else confirm).inner_text().split())
        log.info(f"  текст предупреждения: «{warning}»")

        # Стандартный текст hh всегда упоминает переезд («…вы не указали, что хотите переехать…»),
        # поэтому слова о переезде ищем только в самой вакансии
        rules = self.cfg.relocation
        card_text = " ".join(card.inner_text().split()).lower()
        keyword = next((k for k in rules.decline_keywords if k.lower() in card_text), None)
        log.info(f"  удалённая работа: {'да' if vac.remote else 'нет'}, переезд в вакансии: {keyword or 'нет'}")

        reason = None
        if not rules.confirm_other_region:
            reason = "вакансия в другом регионе/стране ([relocation] confirm_other_region = false)"
        elif keyword:
            reason = f"вакансия с переездом (в карточке есть «{keyword}»)"
        elif rules.decline_if_not_remote and not vac.remote:
            reason = "вакансия в другом регионе без удалёнки — нужен переезд"
        if reason:
            log.info(f"  → отказываюсь: {reason}")
            abort = self.page.locator(S.RELOCATION_ABORT).filter(visible=True)
            if abort.count():
                abort.first.click()
            else:
                self.page.keyboard.press("Escape")
            return Result(Status.SKIPPED, reason, remember=True)

        self._pause()
        log.info("  → соглашаюсь: вакансия в другом регионе, но переезд не нужен")
        confirm.click()
        try:
            confirm.wait_for(state="hidden", timeout=5_000)
        except PlaywrightError:
            pass
        return None

    def _handle_questions(self, vac: Vacancy) -> Result:
        """Страница с вопросами работодателя.

        Отвечаем, только если вопрос ровно один и он о зарплате: пишем ответ из config,
        прикладываем сгенерированное письмо и откликаемся. Иначе — назад к выдаче.
        """
        log.info(f"  hh открыл страницу с вопросами работодателя: {self.page.url}")
        try:
            self.page.locator(S.QUESTION_TEXT).first.wait_for(timeout=5_000)
        except PlaywrightError:
            return self._skip_questions("отдельная страница отклика без вопросов (пока не обрабатываем)")
        questions = [" ".join(t.split()) for t in self.page.locator(S.QUESTION_TEXT).all_inner_texts()]
        log.info(f"  вопросов: {len(questions)}")
        for i, question in enumerate(questions, 1):
            log.info(f"    {i}. {question}")

        if self.cfg.questions.skip_all:
            return self._skip_questions("вопросы работодателя при отклике ([questions] skip_all)", questions=questions)
        if self.cfg.questions.skip_tests and self._is_test():
            return self._skip_questions("тест: вопросы с вариантами ответа ([questions] skip_tests)", questions=questions)
        problem = self._select_resume(self.page, vac)  # на странице вопросов — тот же выбор «Резюме для отклика»
        if problem:
            return self._skip_questions(problem[0], remember=problem[1])
        if self._visible(self.page.locator(S.HIDDEN_RESUME_WARNING)):
            return self._skip_questions(HIDDEN_RESUME)

        if self.form_ai is not None:
            filled = self._fill_form_with_ai(vac, questions)
            if isinstance(filled, Result):
                return filled
            return self._send_questions_form(vac, filled, "с ответами ИИ на анкету")

        rules = self.cfg.questions
        if not rules.answer_salary:
            return self._skip_questions("вопросы работодателя ([questions] answer_salary = false)", questions=questions)
        if len(questions) != 1:
            return self._skip_questions(f"вопросов работодателя {len(questions)} — отвечаем только на один о зарплате",
                                        questions=questions)
        keyword = next((k for k in rules.salary_keywords if k.lower() in questions[0].lower()), None)
        if not keyword:
            return self._skip_questions("вопрос работодателя не о зарплате", questions=questions)
        answer_box = self.page.locator(S.QUESTION_BLOCK).first.locator("textarea")
        if not answer_box.count():
            return self._skip_questions("у вопроса о зарплате нет поля для ответа (варианты выбора)",
                                        questions=questions)
        log.info(f"  вопрос о зарплате (нашёл «{keyword}») → отвечаю: «{rules.salary_answer}»")
        self._pause()
        answer_box.first.fill(rules.salary_answer)
        return self._send_questions_form(vac, [(questions[0], rules.salary_answer)], "с ответом о зарплате")

    def _fill_form_with_ai(self, vac: Vacancy, questions: list[str]) -> list[tuple[str, str]] | Result:
        """Анкета работодателя через нейросеть: читаем форму, получаем ответы, заполняем. Ошибка → пропуск."""
        form = [FormQuestion(**raw) for raw in self.page.evaluate(_FORM_JS, {
            "block": S.QUESTION_BLOCK, "question": S.QUESTION_TEXT})]
        for q in form:
            options = f": {' | '.join(q.options)}" if q.options else ""
            log.info(f"    [{_FORM_KIND.get(q.kind, q.kind)}] {q.text[:100]}{options[:160]}")
        unknown = [q for q in form if q.kind == "unknown"]
        if unknown:
            return self._skip_questions(f"в анкете поле, которое программа не умеет заполнять: «{unknown[0].text[:60]}»",
                                        questions=questions)
        if len(form) > self.cfg.questions.max_ai_questions:
            return self._skip_questions(f"в анкете {len(form)} вопросов — больше лимита "
                                        f"[questions] max_ai_questions = {self.cfg.questions.max_ai_questions}",
                                        questions=questions)
        sensitive = next((SENSITIVE.search(q.text) for q in form if SENSITIVE.search(q.text)), None)
        if sensitive:
            return self._skip_questions(f"в анкете «{sensitive.group(0)}» — такие вопросы решаете вы", questions=questions)
        log.info(f"  … ИИ заполняет анкету ({len(form)} вопр.)" + self._by_resume())
        started = time.monotonic()
        try:
            fill = self.ai.fill_form(self._resume_text(), self.cfg.ai.context, f"«{vac.title}» — {vac.company}", form)
        except AiError as e:
            return self._skip_questions(f"ИИ не смог заполнить анкету: {e}", remember=False, questions=questions)
        if not fill.can_answer:
            return self._skip_questions(f"ИИ: {fill.reason}", questions=questions)
        log.info(f"  ответы готовы за {time.monotonic() - started:.1f} с:")
        for note in self.ai.notes:  # где страховки поправили модель
            log.info(f"  ⚑ {note}")
        pairs = []
        for answer in fill.answers:
            log.success(f"    {answer.question.text[:70]} → {answer.describe()[:200] or '(ничего не отмечаю)'}")
            if not self._put_answer(answer):
                self._snapshot(vac.id, "questions-fill")
                return self._skip_questions(f"не удалось заполнить вопрос «{answer.question.text[:60]}»",
                                            remember=False, questions=questions)
            pairs.append((answer.question.text, answer.describe()))
        return pairs

    def _put_answer(self, answer: FormAnswer) -> bool:
        """Вписывает ответ в форму: текст в поле, варианты — кликом по подписи. True — получилось."""
        block = self.page.locator(S.QUESTION_BLOCK).nth(answer.question.index)
        self._pause()
        if answer.question.kind == "text":
            box = block.locator("textarea, input[type='text']").first
            box.fill(answer.text)
            return box.input_value().strip() == answer.text.strip()
        inputs = block.locator("input[type='radio'], input[type='checkbox']")
        for k in answer.choices:
            box = inputs.nth(k)
            if box.is_checked():
                continue
            label = box.locator("xpath=ancestor::label[1]")
            try:
                (label if label.count() else box).first.click()
            except PlaywrightError:
                pass
            if not box.is_checked():
                box.check(force=True)  # кастомные переключатели hh: если клик по подписи не сработал
            if not box.is_checked():
                return False
        return True

    def _send_questions_form(self, vac: Vacancy, answers: list[tuple[str, str]], what: str) -> Result:
        """Письмо (если включено) + «Откликнуться» на странице вопросов."""
        letter = self.cfg.letter.mode != "none"
        if letter:
            form = self._open_questions_letter()
            if form is None:
                self._snapshot(vac.id, "questions-letter")
                return self._skip_questions("не открылось поле сопроводительного письма", remember=False)
            scope, textarea, save = form
            if not self._write_letter(scope, textarea, vac):
                return self._skip_questions("не удалось получить сопроводительное письмо", remember=False)
            if save is not None:
                error = self._submit(scope, save, "«Сохранить» (письмо)", questions_page=True, until_hidden=True)
                if error:
                    self._snapshot(vac.id, "questions-letter-save")
                    return self._skip_questions(f"письмо не сохранилось: {error}", remember=False)
        else:
            log.info("  письма отключены ([letter] mode = none) — отправляю только ответ")

        submit = self.page.locator(S.MODAL_SUBMIT).filter(visible=True).first
        label = "«Откликнуться» (ответ + письмо)" if letter else "«Откликнуться» (ответ)"
        error = self._submit(self.page, submit, label, questions_page=True, check_resume=True)
        if error:
            if error == RESUME_CHANGED:
                self._snapshot_once(vac.id, "resume-changed")
                return self._skip_questions(error, remember=False)
            if LIMIT_TEXT.search(error):
                return Result(Status.LIMIT, "hh сообщил о лимите откликов")
            self._snapshot(vac.id, "questions-submit")
            self._back_to_results(direct=True)
            return Result(Status.FAILED, f"страница вопросов: {error}")

        log.success(f"  ✓ ОТКЛИК ОТПРАВЛЕН {what}" + (" и сопроводительным письмом" if letter else ""))
        try:
            self._back_to_results(direct=True)
        except PlaywrightError as e:  # отклик уже ушёл — неудачный возврат к выдаче не делает его ошибкой
            log.warning(f"  ! не удалось вернуться к выдаче ({(str(e).splitlines() or [''])[0][:100]}) — "
                        "вернусь перед следующей вакансией")
        return Result(Status.APPLIED, reason=f"анкета: {len(answers)} вопр.", letter=letter, answers=answers)

    def _open_questions_letter(self, timeout: float = 10) -> tuple[Locator | Page, Locator, Locator | None] | None:
        """«Сопроводительное письмо → Добавить» на странице вопросов.

        Возвращает (где искать «Сгенерировать», поле письма, кнопка «Сохранить» или None, если поле встроено).
        """
        letter_input = self.page.locator(S.LETTER_INPUT).filter(visible=True)
        if not letter_input.count():
            toggle = self.page.locator(S.LETTER_TOGGLE).filter(visible=True)
            if not toggle.count():
                log.warning("  ! нет кнопки «Сопроводительное письмо → Добавить»")
                return None
            self._pause()
            log.info("  → нажимаю «Сопроводительное письмо → Добавить»")
            toggle.first.click()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                dialog = self.page.locator(S.DIALOG).filter(has=self.page.locator(S.LETTER_INPUT)).filter(visible=True)
                if dialog.count():
                    dialog = dialog.last
                    save = dialog.locator(S.LETTER_SUBMIT).or_(dialog.get_by_role("button", name=SAVE_BUTTON_TEXT))
                    log.info("  открылось окно «Сопроводительное письмо»")
                    return dialog, dialog.locator(S.LETTER_INPUT).first, save.first
                if letter_input.count():
                    log.info("  поле письма появилось на странице")
                    return self.page, letter_input.first, None
            except PlaywrightError:
                pass
            control.sleep(0.3)
        return None

    def _skip_questions(self, reason: str, remember: bool = True, questions: list[str] | None = None) -> Result:
        """Вопросы работодателя, на которые не отвечаем, — отматываем назад к выдаче."""
        log.info(f"  пропускаю: {reason}")
        self._back_to_results()
        return Result(Status.SKIPPED, reason, remember=remember, questions=questions)

    def _back_to_results(self, direct: bool = False) -> None:
        """Возврат к выдаче: «Назад» в браузере, а после отправки формы — сразу на страницу выдачи."""
        log.info("  ↩ " + ("возвращаюсь к выдаче" if direct else "отматываю назад к выдаче"))
        self._close_dialogs()
        if not direct and self.page.url != self._search_url:
            try:
                self.page.go_back(wait_until="domcontentloaded")
            except PlaywrightError:
                pass
        if self.page.url != self._search_url or self._questions_shown():
            open_url(self.page, self._search_url)
        self._close_dialogs()

    def _is_test(self) -> bool:
        """В анкете есть вопросы с вариантами ответа (флажки, переключатели) — это тест."""
        choice = f'{S.QUESTION_BLOCK} input[type="checkbox"], {S.QUESTION_BLOCK} input[type="radio"]'
        return self.page.locator(choice).count() > 0

    def _questions_shown(self) -> bool:
        return self._visible(self.page.locator(S.QUESTIONS))

    def _handle_modal(self, vac: Vacancy, card: Locator) -> Result:
        control.sleep(0.5)  # страница вопросов может дорисоваться чуть позже кнопки
        if not self.on_search_page() or self._questions_shown():
            return self._handle_questions(vac)
        dialog = self._response_dialog()
        problem = self._select_resume(dialog, vac)  # hh подставил не то резюме — выбрать нужное из списка
        if problem:
            self._close_dialogs()
            return Result(Status.SKIPPED, problem[0], remember=problem[1])
        if self._visible(dialog.locator(S.HIDDEN_RESUME_WARNING)):
            self._close_dialogs()
            return Result(Status.SKIPPED, HIDDEN_RESUME, remember=True)

        letter = False
        no_letters = self.cfg.letter.mode == "none"
        textarea = dialog.locator(S.LETTER_INPUT)
        if textarea.count() and not no_letters:
            letter = self._write_letter(dialog, textarea.first, vac)
            if not letter:
                self._close_dialogs()
                return Result(Status.SKIPPED, "не удалось получить сопроводительное письмо")
        elif textarea.count():
            log.info("  письма отключены ([letter] mode = none) — откликаюсь без письма")
        elif no_letters:
            log.info("  письмо необязательное, письма отключены ([letter] mode = none) — откликаюсь без письма")
        else:
            letter = self._optional_letter(dialog, vac)
            if letter is None:  # окно письма не закрылось — и отклик не отправить
                self._close_dialogs()
                return Result(Status.SKIPPED, "не удалось приложить необязательное письмо")

        submit = dialog.locator(S.MODAL_SUBMIT).first
        if no_letters and textarea.count() and not self._wait_enabled(submit, 3):
            self._close_dialogs()
            return Result(Status.SKIPPED, "работодатель требует сопроводительное письмо, а письма отключены",
                          remember=True)
        error = self._submit(dialog, submit, "«Откликнуться» в окне", check_resume=True)
        if error:
            if error == RESUME_CHANGED:
                self._snapshot_once(vac.id, "resume-changed")
                self._close_dialogs()
                return Result(Status.SKIPPED, error)
            if LIMIT_TEXT.search(error) or self._limit_reached():
                self._close_dialogs()
                return Result(Status.LIMIT, "hh сообщил о лимите откликов")
            if "вопрос" in error or not self.on_search_page() or self._questions_shown():
                return self._handle_questions(vac)
            self._snapshot(vac.id, "modal-submit")
            self._close_dialogs()
            return Result(Status.FAILED, error)

        log.success("  ✓ ОТКЛИК ОТПРАВЛЕН" + (" вместе с сопроводительным письмом" if letter else " (без письма)"))
        self._log_card_state(card)
        self._close_dialogs()
        return Result(Status.APPLIED, letter=letter)

    def _optional_letter(self, dialog: Locator | Page, vac: Vacancy) -> bool | None:
        """Письмо необязательное: hh прячет поле за кнопкой «Добавить сопроводительное». Раскрываем и пишем
        (раньше такие отклики уходили без письма). Не вышло — письмо необязательное, откликаемся без него
        (False). None — окно письма не закрылось, и отклик отправить нельзя."""
        toggle = self._letter_toggle(dialog)
        if toggle is None:
            log.warning("  ! в окне нет ни поля для письма, ни кнопки «Добавить сопроводительное» — откликаюсь без письма")
            self._snapshot_once(vac.id, "modal-no-letter")
            return False
        self._pause()
        log.info(f"  письмо необязательное → нажимаю «{' '.join(toggle.inner_text().split()) or 'Добавить сопроводительное'}»")
        toggle.click()
        form = self._wait_modal_letter(dialog)
        if form is None:
            log.warning("  ! поле письма не появилось — откликаюсь без письма")
            self._snapshot_once(vac.id, "modal-letter-form")
            return False
        scope, textarea, save = form
        if not self._write_letter(scope, textarea, vac):
            log.warning("  ! письмо не получилось — оно необязательное, откликаюсь без него")
            return False if save is None else self._close_letter_window(scope)
        if save is not None:
            error = self._submit(scope, save, "«Сохранить» (письмо)")
            if error:
                log.warning(f"  ! письмо не сохранилось ({error}) — откликаюсь без него")
                return self._close_letter_window(scope)
        return True

    def _letter_toggle(self, dialog: Locator | Page) -> Locator | None:
        """Кнопка «Добавить сопроводительное» в окне отклика: data-qa, как у других кнопок письма hh, или по тексту."""
        for candidate in (dialog.locator(S.LETTER_TOGGLE),
                          dialog.get_by_role("button", name=ADD_LETTER_TEXT),
                          dialog.get_by_text(ADD_LETTER_TEXT)):
            visible = candidate.filter(visible=True)
            if visible.count():
                return visible.first
        return None

    def _wait_modal_letter(self, dialog: Locator | Page, timeout: float = 8
                           ) -> tuple[Locator | Page, Locator, Locator | None] | None:
        """После «Добавить сопроводительное»: поле в самом окне отклика (кнопки «Сохранить» нет) или отдельное
        окно «Сопроводительное письмо» поверх него — (где искать «Сгенерировать», поле, «Сохранить» или None)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                inline = dialog.locator(S.LETTER_INPUT).filter(visible=True)
                if inline.count():
                    log.info("  поле письма раскрылось в окне отклика")
                    return dialog, inline.first, None
                separate = (self.page.locator(S.DIALOG).filter(has=self.page.locator(S.LETTER_INPUT))
                            .filter(has_not=self.page.locator(S.MODAL_SUBMIT)).filter(visible=True))
                if separate.count():
                    window = separate.last
                    save = window.locator(S.LETTER_SUBMIT).or_(window.get_by_role("button", name=SAVE_BUTTON_TEXT))
                    log.info("  открылось окно «Сопроводительное письмо»")
                    return window, window.locator(S.LETTER_INPUT).first, save.first
            except PlaywrightError:
                pass
            control.sleep(0.3)
        return None

    def _close_letter_window(self, window: Locator | Page) -> bool | None:
        """Закрыть отдельное окно письма и вернуться к окну отклика. False — вернулись (отклик без письма),
        None — окно отклика пропало."""
        close = window.get_by_role("button", name=CLOSE_BUTTON_TEXT).filter(visible=True)
        try:
            if close.count():
                close.first.click()
            else:
                self.page.keyboard.press("Escape")
            window.wait_for(state="hidden", timeout=3_000)
        except PlaywrightError:
            pass
        return False if self._visible(self._response_dialog().locator(S.MODAL_SUBMIT)) else None

    def _snapshot_once(self, vacancy_id: str, tag: str) -> None:
        """Снимок страницы — один на запуск для каждого вида: если hh поменял вёрстку, разобраться хватит одного."""
        taken = self.__dict__.setdefault("_snapshots_taken", set())
        if tag not in taken:
            taken.add(tag)
            self._snapshot(vacancy_id, tag)

    def _handle_quick(self, vac: Vacancy, card: Locator) -> Result:
        if self.choice is not None:
            self.resume_unchecked = True
            log.warning("  ! hh отправил отклик сразу, без окна — выбрать резюме было негде, ушло то, что hh подставил "
                        f"сам; письмо — по резюме «{short(self.choice.resume.title)}»")
        if self.cfg.letter.mode == "none":
            log.success("  ✓ ОТКЛИК ОТПРАВЛЕН сразу (письма отключены — не прикладываю)")
            self._log_card_state(card)
            return Result(Status.APPLIED)
        log.success("  ✓ ОТКЛИК ОТПРАВЛЕН сразу — прикладываю письмо")
        informer = card.locator(S.LETTER_INFORMER)
        informer = informer.first if informer.count() else self.page.locator(S.LETTER_INFORMER).last
        toggle = informer.locator(S.LETTER_TOGGLE)
        if toggle.count() == 0:
            log.warning("  ! кнопки «Приложить письмо» нет — отклик остаётся без письма")
            return Result(Status.APPLIED, "без письма: нет кнопки «Приложить письмо»")

        self._pause()
        log.info("  → нажимаю «Приложить письмо»")
        toggle.first.click()
        form = self._wait_letter_form(informer)
        if form is None:
            self._snapshot(vac.id, "letter-form")
            log.warning("  ! форма письма не появилась — отклик остаётся без письма")
            return Result(Status.APPLIED, "без письма: форма письма не появилась")

        scope, textarea, submit = form
        if not self._write_letter(scope, textarea, vac):
            self._close_dialogs()
            return Result(Status.APPLIED, "без письма: не удалось получить текст письма")
        error = self._submit(scope, submit, "«Отправить» (письмо)")
        if error:
            if VIEWED_TEXT in error:
                # Бот работодателя успел открыть отклик — письмо уже не приложить, просто закрываем
                log.warning("  ! hh: «Отклик уже просмотрен работодателем» — письмо не приложить, закрываю окно")
            else:
                self._snapshot(vac.id, "letter-submit")
            self._close_dialogs()
            return Result(Status.APPLIED, f"без письма: {error}")

        log.success("  ✓ СОПРОВОДИТЕЛЬНОЕ ПИСЬМО ОТПРАВЛЕНО")
        self._log_card_state(card)
        self._close_dialogs()
        return Result(Status.APPLIED, letter=True)

    def _wait_letter_form(self, informer: Locator, timeout: float = 10) -> tuple[Locator | Page, Locator, Locator] | None:
        """Ищет форму письма после «Приложить письмо»: (где искать кнопки, поле, кнопка отправки)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                # окно «Сопроводительное письмо»: «Отправить» лежит в подвале окна, вне формы
                dialog = (
                    self.page.locator('[role="dialog"]')
                    .filter(has=self.page.locator(S.LETTER_INPUT))
                    .filter(visible=True)
                )
                if dialog.count():
                    dialog = dialog.last
                    submit = dialog.locator(f"{S.LETTER_SUBMIT}, {S.MODAL_SUBMIT}").or_(
                        dialog.get_by_role("button", name=SEND_BUTTON_TEXT)
                    )
                    log.info("  открылось окно «Сопроводительное письмо»")
                    return dialog, dialog.locator(S.LETTER_INPUT).first, submit.first
                # форма раскрылась прямо в плашке «Ваш отклик отправлен»
                textarea = informer.locator("textarea").filter(visible=True)
                if textarea.count():
                    submit = informer.locator(S.LETTER_SUBMIT).or_(
                        informer.get_by_role("button", name=SEND_BUTTON_TEXT)
                    )
                    log.info("  форма письма раскрылась в карточке")
                    return informer, textarea.first, submit.first
            except PlaywrightError:
                pass
            control.sleep(0.3)
        return None

    # --- сопроводительное письмо ---

    def _write_letter(self, scope: Locator | Page, textarea: Locator, vac: Vacancy) -> bool:
        """Заполняет поле письма: генерацией hh (generate), нейросетью (ai) или готовым текстом (template)."""
        if self.cfg.letter.mode == "template":
            return self._letter_done("template", self._fill_letter(
                textarea, self.cfg.letter.template_text, vac, "готовое письмо из настроек", "[letter] template_text"))
        if self.cfg.letter.mode == "ai":
            return self._letter_done("ai", self._ai_letter(textarea, vac)) or self._letter_done("fallback", self._fill_letter(
                textarea, self.cfg.letter.fallback_text, vac, "запасной текст письма", "[letter] fallback_text"))
        before = textarea.input_value().strip()
        if before:
            log.debug(f"  в поле письма уже есть текст ({len(before)} симв.)")
        generate = scope.locator(S.GENERATE_LETTER).or_(scope.get_by_role("button", name="Сгенерировать")).first
        if self.generate_failures >= GENERATE_GIVE_UP:
            log.info("  генерация hh в этом запуске не работает — письмо без неё")
        elif generate.count():
            self._pause()
            log.info("  → нажимаю «Сгенерировать» и жду текст письма…"
                     + (" (hh пишет его по выбранному резюме)" if self.choice is not None else ""))
            generate.click()
            text = self._wait_generated(textarea, before)
            if text:
                self.generate_failures = 0
                log.success(f"  ✓ текст письма готов ({len(text)} симв.): «{_preview(text)}»")
                log.debug(f"  полный текст письма:\n{text}")
                return self._letter_done("hh", True)
            self.generate_failures += 1
            log.warning(f"  ! письмо не появилось за {self.cfg.letter.generate_timeout:.0f} с")
            if self.generate_failures == GENERATE_GIVE_UP:
                log.warning(f"  ! генерация hh не дала письма {GENERATE_GIVE_UP} раза подряд — дальше в этом запуске "
                            "«Сгенерировать» не нажимаю (по минуте на вакансию), письмо — "
                            + ("нейросетью" if self.ai is not None else "запасным текстом"))
        else:
            log.warning("  ! кнопки «Сгенерировать» нет (проверьте подписку)")

        if self.ai is not None and self._ai_letter(textarea, vac):  # без подписки письмо пишет нейросеть
            return self._letter_done("ai", True)
        return self._letter_done("fallback", self._fill_letter(textarea, self.cfg.letter.fallback_text, vac,
                                                               "запасной текст письма", "[letter] fallback_text"))

    def _letter_done(self, kind: str, ok: bool) -> bool:
        """Запомнить, какое письмо ушло (для воронки на вкладке «Статистика»)."""
        if ok:
            self.letter_kind = kind
        return ok

    def _ai_letter(self, textarea: Locator, vac: Vacancy) -> bool:
        """Письмо нейросетью по резюме, контексту и описанию вакансии."""
        if self.ai is None:
            log.warning("  ! нейросеть для писем не настроена («Настройки» → «ИИ-ответы в чатах»)")
            return False
        description = fetch_vacancy_text(self.page, vac) or vac.snippet
        log.info(f"  … ИИ пишет письмо{self._by_resume()} (описание вакансии: {len(description)} симв.)")
        started = time.monotonic()
        try:
            text = self.ai.write_letter(self._resume_text(), self.cfg.ai.context, vac.title, vac.company, description,
                                        self.cfg.letter.ai_max_chars, self.cfg.letter.experience_first,
                                        self.cfg.letter.ai_prompt)
        except AiError as e:
            log.warning(f"  ! нейросеть не написала письмо: {e}")
            return False
        if len(text) < self.cfg.letter.min_length:
            log.warning(f"  ! письмо от нейросети слишком короткое ({len(text)} симв.)")
            return False
        self._pause()
        if not self._put_letter(textarea, text):
            return False
        log.success(f"  ✓ письмо от ИИ готово за {time.monotonic() - started:.1f} с ({len(text)} симв.): «{_preview(text)}»")
        log.debug(f"  полный текст письма:\n{text}")
        return True

    def _fill_letter(self, textarea: Locator, template: str, vac: Vacancy, what: str, setting: str) -> bool:
        if not template.strip():
            log.warning(f"  ! текст письма не задан ({setting} в настройках)")
            return False
        text = template.strip().replace("{vacancy}", vac.title).replace("{company}", vac.company)
        self._pause()
        if not self._put_letter(textarea, text):
            return False
        log.info(f"  → вставил {what} ({len(text)} симв.): «{_preview(text)}»")
        log.debug(f"  полный текст письма:\n{text}")
        return True

    def _put_letter(self, textarea: Locator, text: str, wait: float = 10) -> bool:
        """Вписать письмо в поле. Пока hh «генерирует» письмо, поле заблокировано: раньше fill ждал 20 с
        и вакансия записывалась ошибкой (хотя при быстром отклике отклик уже ушёл). Ждём, пока поле освободится,
        но недолго; не освободилось — письмо не вставляем, вакансия обрабатывается дальше как без письма."""
        deadline = time.monotonic() + wait
        while True:
            try:
                if textarea.is_enabled() and textarea.is_editable():
                    textarea.fill(text, timeout=10_000)
                    return True
            except PlaywrightError as e:
                if "closed" in str(e).lower():
                    raise
                log.debug(f"  поле письма не заполнилось: {(str(e).splitlines() or [''])[0][:120]}")
            if time.monotonic() > deadline:
                log.warning("  ! поле письма заблокировано (hh так и не закончил «генерировать» письмо) — "
                            "письмо не вставлено")
                return False
            control.sleep(0.5)

    def _wait_generated(self, textarea: Locator, before: str) -> str:
        """Ждёт, пока текст в поле появится и перестанет меняться."""
        cfg = self.cfg.letter
        deadline = time.monotonic() + cfg.generate_timeout
        last, changed_at = before, None
        next_progress = time.monotonic() + 5
        while time.monotonic() < deadline:
            control.sleep(0.4)
            value = textarea.input_value().strip()
            now = time.monotonic()
            if value != last:
                last, changed_at = value, now
                continue
            if changed_at is not None and len(value) >= cfg.min_length and now - changed_at >= LETTER_SETTLE_SECONDS:
                return value
            if now >= next_progress:
                log.info(f"  …генерация идёт (в поле {len(value)} симв.)")
                next_progress = now + 5
        current = textarea.input_value().strip()
        if len(current) >= cfg.min_length:
            log.warning("  ! новый текст не появился — использую тот, что уже есть в поле")
            return current
        return ""

    # --- вспомогательное ---

    def _submit(
        self,
        scope: Locator | Page,
        button: Locator,
        label: str,
        questions_page: bool = False,
        until_hidden: bool = False,
        check_resume: bool = False,
    ) -> str | None:
        """Жмёт кнопку отправки и ждёт, пока форма закроется. Возвращает текст ошибки или None.

        questions_page — жмём на странице вопросов: успех, когда она исчезла (или только кнопка,
        если until_hidden — например, «Сохранить» в окне письма). check_resume — «Откликнуться»: прямо перед
        нажатием сверить, что в окне всё ещё выбранное резюме (RESUME_CHANGED — нет).
        """
        if not self._wait_enabled(button, 10):
            if check_resume and self._resume_changed(scope):
                return RESUME_CHANGED
            return f"кнопка {label} неактивна"
        self._pause()
        if check_resume and self._resume_changed(scope):
            return RESUME_CHANGED
        log.info(f"  → нажимаю {label}")
        button.click()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if captcha_shown(self.page):  # hh не отправил форму, а попросил капчу
                raise CaptchaShown()
            if questions_page:
                if not self._visible(button) or (not until_hidden and not self._questions_shown()):
                    return None
            elif not self.on_search_page() or self._questions_shown():
                return "hh открыл страницу с вопросами работодателя"
            elif not self._visible(button):
                return None
            error = self._error_text(scope)
            if error:
                log.debug(f"  hh показал ошибку: «{error}»")
                return error
            control.sleep(0.3)
        return f"после нажатия {label} форма не закрылась"

    def _error_text(self, scope: Locator | Page) -> str | None:
        try:
            error = scope.get_by_text(SUBMIT_ERROR_TEXT).filter(visible=True)
            if error.count():
                return " ".join(error.first.inner_text().split())
        except PlaywrightError:
            pass
        return None

    def _wait_enabled(self, button: Locator, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if button.is_enabled(timeout=1_000):
                    return True
            except PlaywrightError:
                pass
            control.sleep(0.3)
        return False

    # --- резюме в окне отклика ---

    def _resume_text(self) -> str:
        """Текст резюме, по которому нейросеть пишет письмо и отвечает на анкету: того, с которым откликаемся."""
        if self.picker is None or self.choice is None:
            return self.resume_text
        return self.picker.text_for(self.used) or self.resume_text

    def _by_resume(self) -> str:
        return f" по резюме «{short(self.used.title)}»" if self.choice is not None and self.used is not None else ""

    def resume_used(self) -> str | None:
        """С каким резюме ушёл отклик — для таблицы откликов. None — подбор резюме выключен."""
        if self.choice is None:
            return None
        return self.used.title if self.used is not None else "то, что подставил hh (выбрать не удалось)"

    def _target(self) -> MyResume | None:
        """Какое резюме должно быть в окне отклика: подобранное под вакансию ([resumes]), а без подбора — из «Ссылки
        на резюме» или resume= в ссылке поиска. None — не знаем какое (тогда не проверяем)."""
        if self.choice is not None:
            return self.choice.resume
        return self.expected

    def _select_resume(self, scope: Locator | Page, vac: Vacancy) -> tuple[str, bool] | None:
        """Резюме в окне отклика (или на странице вопросов). hh подставляет своё — часто не то, по которому открыт
        поиск или которое подобрано под вакансию. Тогда открываем выпадающий список «Резюме для отклика», читаем,
        какие резюме в нём есть, и отмечаем нужное. Списка нет (резюме одно) — откликаемся с тем, что есть.
        None — дальше отклик; иначе (причина пропуска, запомнить ли пропуск)."""
        target = self._target()
        listed = self._resume_list()
        shown = self._shown_resume(scope) or next((item["title"] for item in listed if item["checked"]), None)
        if shown is None and not listed:
            log.info("  выбора резюме в окне нет — hh откликается резюме, которое подставил сам")
            return None
        log.info(f"  резюме в отклике: «{shown or '?'}»")
        if target is None:
            return None
        if shown is not None and self._is_target(shown, target):
            if self.choice is not None:
                log.info("  ✓ это и есть подобранное резюме — оставляю")
            self.confirmed = target
            return None
        if not self.cfg.auto_select_resume:  # выбор выключен (#31): резюме в окне не трогаем
            log.info(f"  в окне не то резюме (нужно «{short(target.title or target.id)}»), а выбирать его в окне "
                     "выключено (auto_select_resume = false)")
            if self.cfg.skip_on_resume_mismatch:
                return "в окне отклика другое резюме, а выбор резюме выключен (auto_select_resume)", False
            if self.picker is not None:
                self.used = self.picker.by_title(shown) if shown else None
            log.info("  откликаюсь с тем резюме, что выбрано в окне (skip_on_resume_mismatch = false)"
                     + (f": «{short(self.used.title)}» — письмо по нему" if self.used is not None else ""))
            return None
        what = "подобранное под вакансию" if self.choice is not None else "из ссылки на резюме / ссылки поиска"
        log.info(f"  → в окне не то резюме — выбираю {what}: «{short(target.title or target.id)}»")
        error = self._pick_resume(scope, target)
        if error == NO_RESUME_LIST:
            log.info("  выпадающего списка резюме в окне нет (резюме одно?) — откликаюсь с тем, что есть")
            if self.picker is not None:
                self.used = self.picker.by_title(shown) if shown else None
            return None
        if error == HIDDEN_RESUME:
            log.warning(f"  ! резюме «{short(target.title)}» скрыто: {HIDDEN_RESUME}")
            return f"{HIDDEN_RESUME} (резюме «{short(target.title)}»)", True
        now = self._shown_resume(scope)
        if error is None and (now is None or self._is_target(now, target)):
            log.success(f"  ✓ резюме выбрано: «{short(target.title)}»")
            self.confirmed = target
            return None
        error = error or f"в окне осталось «{short(now or '?')}»"
        log.warning(f"  ! не удалось выбрать резюме «{short(target.title or target.id)}»: {error}")
        self._snapshot_once(vac.id, "resume-select")
        if self.cfg.skip_on_resume_mismatch:
            return f"не удалось выбрать резюме «{short(target.title or target.id)}» ({error})", False
        if self.picker is not None:
            self.used = self.picker.by_title(now) if now else None
        log.info("  откликаюсь с тем резюме, что выбрано в окне (skip_on_resume_mismatch = false)"
                 + (f": «{short(self.used.title)}» — письмо по нему" if self.used is not None else ""))
        return None

    def _resume_changed(self, scope: Locator | Page) -> bool:
        """Перед «Откликнуться»: в окне уже не то резюме, которое выбрали и сверили (hh мог сбросить выбор, пока
        писалось письмо). Проверяем, только если пропускать несовпадение включено (skip_on_resume_mismatch) и в окне
        видно название; иначе отклик уходит как есть."""
        target = self.confirmed
        if target is None or not self.cfg.skip_on_resume_mismatch:
            return False
        shown = self._shown_resume(scope)
        if shown is None or self._is_target(shown, target):
            return False
        log.warning(f"  ! перед «Откликнуться» в окне другое резюме: «{short(shown)}» вместо «{short(target.title)}» "
                    "— hh сбросил выбор; вакансию пропускаю до следующего запуска")
        return True

    def _is_target(self, title: str, target: MyResume) -> bool:
        """В окне — нужное резюме. Если названия вложены друг в друга («Python-разработчик» и «Senior
        Python-разработчик»), нужно точное совпадение, иначе хватает вхождения (hh мог обрезать название)."""
        if not target.title or not _same_title(title, target.title):
            return False
        others = (self.picker.mine if self.picker is not None else []) + self.hh_resumes
        if not any(r.id != target.id and _same_title(title, r.title) for r in others):
            return True
        return " ".join(title.lower().split()) == " ".join(target.title.lower().split())

    def _pick_resume(self, scope: Locator | Page, target: MyResume) -> str | None:
        """Выпадающий список «Резюме для отклика»: открыть, прочитать, отметить target, закрыть. None — отмечено;
        NO_RESUME_LIST — списка в окне нет; HIDDEN_RESUME — hh требует сделать это резюме видимым; иначе — что
        пошло не так."""
        if not self._resume_list_shown():
            found = self._resume_cell(scope)
            if found is None:
                return NO_RESUME_LIST
            cell, button = found
            if not button and self._no_list:
                return NO_RESUME_LIST
            self._pause()
            try:
                cell.click()
            except PlaywrightError as e:
                log.debug(f"  щелчок по резюме в окне: {(str(e).splitlines() or [''])[0][:120]}")
            # у карточки-кнопки список есть — ждём его; у простой надписи (резюме одно) — недолго, на всякий случай
            deadline = time.monotonic() + (RESUME_LIST_WAIT if button else 3)
            while not self._resume_list_shown():
                if captcha_shown(self.page):  # hh попросил капчу вместо списка — решит человек, вакансия заново
                    raise CaptchaShown()
                if time.monotonic() > deadline:
                    self._no_list = not button
                    return "список «Резюме для отклика» не открылся" if button else NO_RESUME_LIST
                control.sleep(0.3)
        listed = self._resume_list()
        self._remember_list(listed)
        index = next((i for i, item in enumerate(listed) if target.id and item["id"] == target.id), None)
        if index is None:  # ID в списке нет — по названию, если оно однозначно
            same = [i for i, item in enumerate(listed) if target.title and _same_title(item["title"], target.title)]
            index = same[0] if len(same) == 1 else None
        if index is None:
            self._close_resume_list(scope)
            return "его нет в выпадающем списке hh (скрыто или удалено?)"
        item = listed[index]
        if item["title"] and item["title"] != target.title:
            if target.title:
                log.debug(f"  в списке hh резюме называется «{item['title']}»")
            target.title = item["title"]  # название из списка hh — точное: по нему сверяем окно и пишем журнал
        if item["checked"]:
            log.info("  в списке оно уже отмечено")
            self.confirmed = target
            self._close_resume_list(scope)
            return None
        option = self._option(item["id"])
        if option is None:
            self._close_resume_list(scope)
            return "в списке не нашлось, что нажать у этого резюме"
        self._pause()
        try:
            option.click()
        except PlaywrightError as e:
            log.debug(f"  щелчок по резюме в списке: {(str(e).splitlines() or [''])[0][:120]}")
        deadline = time.monotonic() + 4
        checked = False
        while time.monotonic() < deadline:
            if captcha_shown(self.page):
                raise CaptchaShown()
            if self._visible(self.page.locator(S.HIDDEN_RESUME_WARNING)):
                return HIDDEN_RESUME
            now = self._resume_list()
            if not now:
                return None  # список закрылся сам — hh принял выбор (проверим по окну)
            if any(entry["id"] == item["id"] and entry["checked"] for entry in now):
                checked = True
                control.sleep(0.8)  # список обычно закрывается сам — даём ему время
                break
            control.sleep(0.3)
        if not checked and self._resume_list():
            radio = self.page.locator(f'input[type="radio"][value="{item["id"]}"]')
            try:
                (radio.filter(visible=True).first if radio.filter(visible=True).count() else radio.first).check(
                    force=True, timeout=3_000)  # щелчок пришёлся мимо — отметить сам переключатель
            except PlaywrightError:
                pass
            now = self._resume_list()
            if now and not any(entry["id"] == item["id"] and entry["checked"] for entry in now):
                return "резюме в списке не отметилось"
        if self._visible(self.page.locator(S.HIDDEN_RESUME_WARNING)):
            return HIDDEN_RESUME
        self._close_resume_list(scope)
        return None

    def _option(self, resume_id: str) -> Locator | None:
        """Что нажать, чтобы выбрать резюме в открытом списке: пункт выпадающего списка или название в карточке
        шторки. Только видимое — в странице бывают скрытые копии списка."""
        title_of_radio = ("xpath=ancestor::*[descendant::*[@data-qa='resume-title']][1]"
                          "/descendant::*[@data-qa='resume-title'][1]")
        for candidate in (self.page.locator(f'{S.RESUME_OPTION}[data-magritte-select-option="{resume_id}"]'),
                          self.page.locator(f'input[type="radio"][value="{resume_id}"]').locator(title_of_radio)):
            visible = candidate.filter(visible=True)
            if visible.count():
                return visible.first
        return None

    def _remember_list(self, listed: list[dict]) -> None:
        """Что в выпадающем списке hh: в журнал (новый список — подробно, тот же — коротко), в data/resumes.json
        (для «Подставить мои резюме с hh») и названия — подбору резюме: в списке hh они точные."""
        found = [MyResume(item["id"], item["title"]) for item in listed if item["id"]]
        line = "; ".join(f"«{short(item['title'], 50)}»{' (отмечено)' if item['checked'] else ''}" for item in listed)
        key = [(r.id, r.title) for r in found]
        if key == self._list_seen:
            log.debug(f"  в выпадающем списке hh: {line}")
            return
        self._list_seen = key
        log.info(f"  в выпадающем списке hh резюме: {len(listed)} — {line}")
        if not found:
            return
        self.hh_resumes = found
        if self.picker is not None:
            for resume in found:
                mine = self.picker.by_id(resume.id)
                if mine is not None and resume.title and mine.title != resume.title:
                    mine.title = resume.title
        if self.root is not None:
            ids = {r.id for r in found}
            save_list(self.root, found + [r for r in saved_list(self.root) if r.id not in ids])

    def _resume_list(self) -> list[dict]:
        """Резюме в открытом списке «Резюме для отклика» (выпадающий список или шторка): {id, title, checked}."""
        try:
            return self.page.evaluate(_RESUME_LIST_JS, {"option": S.RESUME_OPTION, "title": S.MODAL_RESUME_TITLE})
        except PlaywrightError:
            return []

    def _resume_list_shown(self) -> bool:
        """Список резюме на экране: видно хотя бы одно резюме в нём."""
        return bool(self._resume_list())

    def _shown_resume(self, scope: Locator | Page) -> str | None:
        """Название резюме, выбранного в окне отклика, — не из списка «Резюме для отклика»."""
        titles = scope.locator(S.MODAL_RESUME_TITLE)
        try:
            for i in range(min(titles.count(), 12)):
                title = titles.nth(i)
                if title.locator(_IN_RESUME_LIST).count():
                    continue
                text = " ".join(title.inner_text().split()) if title.is_visible() else ""
                if text:
                    return text
        except PlaywrightError:
            pass
        return None

    def _resume_cell(self, scope: Locator | Page) -> tuple[Locator, bool] | None:
        """Карточка выбранного резюме в окне — по щелчку hh открывает выпадающий список резюме. (что нажимать,
        кнопка ли это: у карточки-кнопки список точно есть, у простой надписи — скорее всего, резюме одно)."""
        titles = scope.locator(S.MODAL_RESUME_TITLE)
        for i in range(min(titles.count(), 12)):
            title = titles.nth(i)
            if title.locator(_IN_RESUME_LIST).count():
                continue
            if not self._visible(title):
                continue
            button = title.locator("xpath=ancestor::*[@role='button'][1]")
            return (button.first, True) if button.count() else (title, False)
        return None

    def _close_resume_list(self, scope: Locator | Page) -> None:
        """Список не закрылся сам: у шторки — крестик, выпадающий список — повторный щелчок по резюме в окне
        (как у человека), иначе Escape. Крестик ищем только в отдельном слое без «Откликнуться»: иначе он закрыл
        бы само окно отклика."""
        if not self._resume_list():
            return
        layer = (self.page.locator(S.DIALOG)
                 .filter(has=self.page.locator(f"{S.RESUME_OPTION}, {S.RESUME_RADIO}"))
                 .filter(has_not=self.page.locator(S.MODAL_SUBMIT)).filter(visible=True))
        close = (layer.last.locator(S.MODAL_CLOSE).or_(layer.last.get_by_role("button", name=CLOSE_BUTTON_TEXT))
                 .filter(visible=True)) if layer.count() else None
        log.debug("  закрываю список «Резюме для отклика»")
        try:
            if close is not None and close.count():
                close.first.click()
            elif (cell := self._resume_cell(scope)) is not None and cell[1]:
                cell[0].click()
            else:
                self.page.keyboard.press("Escape")
        except PlaywrightError:
            pass
        deadline = time.monotonic() + 3
        while self._resume_list() and time.monotonic() < deadline:
            control.sleep(0.3)

    def _response_dialog(self) -> Locator | Page:
        dialog = self.page.locator('[role="dialog"]').filter(has=self.page.locator(S.MODAL_SUBMIT))
        return dialog.last if dialog.count() else self.page

    def _card(self, vacancy_id: str) -> Locator:
        marker = self.page.locator(f'[id="{vacancy_id}"], a[href*="/vacancy/{vacancy_id}?"]')
        return self.page.locator(S.VACANCY_CARD).filter(has=marker).first

    def _log_card_state(self, card: Locator) -> None:
        try:
            status = card.get_by_text(RESPONDED_TEXT).first
            status.wait_for(timeout=3_000)
            log.info(f"  карточка вакансии теперь: «{' '.join(status.inner_text().split())}»")
        except PlaywrightError:
            log.debug("  карточка вакансии не показала статус отклика")

    def _close_dialogs(self) -> None:
        """Закрывает всплывающие окна: крестик, кнопка «Закрыть»/«Отменить», в крайнем случае Escape.

        Если окно так и не закрылось — перезагружает страницу, иначе оно перекроет следующую вакансию.
        Окно капчи не трогаем: его решает человек.
        """
        if captcha_shown(self.page):
            return
        for _ in range(3):
            try:
                dialogs = self.page.locator(S.DIALOG).filter(visible=True)
                if not dialogs.count():
                    return
                dialog = dialogs.last
                close = (
                    dialog.locator(S.MODAL_CLOSE)
                    .or_(dialog.get_by_role("button", name=CLOSE_BUTTON_TEXT))
                    .filter(visible=True)
                )
                if close.count():
                    log.debug(f"  закрываю окно кнопкой «{close.first.inner_text().strip() or '×'}»")
                    close.first.click()
                else:
                    log.debug("  закрываю всплывающее окно (Escape)")
                    self.page.keyboard.press("Escape")
                control.sleep(0.7)
            except PlaywrightError:
                break
        if self._visible(self.page.locator(S.DIALOG)):
            log.warning("  ! всплывающее окно не закрывается — перезагружаю страницу")
            self.page.reload(wait_until="domcontentloaded")

    def _limit_reached(self) -> bool:
        return self._visible(self.page.get_by_text(LIMIT_TEXT))

    @staticmethod
    def _visible(locator: Locator) -> bool:
        try:
            return locator.filter(visible=True).count() > 0
        except PlaywrightError:
            return False

    def _pause(self) -> None:
        limits = self.cfg.limits
        control.sleep(random.uniform(limits.action_delay_min, limits.action_delay_max))

    def _snapshot(self, vacancy_id: str, tag: str) -> None:
        """Скриншот + HTML страницы — чтобы по ним поправить селекторы, если hh поменял вёрстку."""
        if not self.cfg.logs.snapshots:
            log.debug(f"  снимок страницы ({tag}) не сохраняю: [logs] snapshots = false")
            return
        base = self.snapshots_dir / f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{vacancy_id}_{tag}"
        try:
            self.snapshots_dir.mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=f"{base}.png")
            Path(f"{base}.html").write_text(self.page.content(), encoding="utf-8")
            log.info(f"  сохранил скриншот и HTML: {base}.png")
        except Exception as e:
            log.debug(f"  не удалось сохранить снимок страницы: {e}")


def _preview(text: str, limit: int = 90) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _same_title(a: str, b: str) -> bool:
    a, b = (" ".join(x.lower().split()) for x in (a, b))
    return a == b or a in b or b in a
