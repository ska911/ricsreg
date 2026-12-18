"""Работа с сайтом reg.rikc.by для одного пользователя (браузерная часть).

Логика взята из однопользовательской версии, но все настройки (логин, предмет,
пункт и т. д.) передаются в объекте Cfg, а не берутся из переменных окружения.

Предохранители:
  * кнопка «Пройти» нажимается только внутри карточки нужного пункта;
  * «Доступных сеансов: 0» в карточке предмета = запись уже есть;
  * при неудачном входе работа для пользователя останавливается;
  * при автозаписи карточка сеанса обязана содержать «Учебный предмет» (strict).
"""
import asyncio
import logging
import os
import re
from dataclasses import dataclass

from playwright.async_api import Page

log = logging.getLogger(__name__)

BASE = os.getenv("RIKZ_BASE_URL", "https://reg.rikc.by").rstrip("/")
MODULE_URL = BASE + os.getenv("RIKZ_MODULE_PATH", "/module/1")


@dataclass
class Cfg:
    login: str
    password: str
    subject: str
    lang: str = "русский"
    region: str = ""
    point: str = ""
    date: str = ""  # ДД.ММ.ГГГГ или пусто
    auto_book: bool = False


class LoginError(Exception):
    pass


@dataclass
class Result:
    status: str  # none | booked | found | already | unknown
    info: str = ""
    png: bytes | None = None
    caption: str = ""


# Ищет карточку предмета: поднимается от заголовка к первому предку с «Перейти».
JS_FIND_CARD = """
(subject) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const target = norm(subject);
  const leaves = [...document.querySelectorAll('body *')]
    .filter(e => e.children.length === 0 && norm(e.textContent) === target);
  for (const el of leaves) {
    let c = el;
    for (let i = 0; i < 8 && c.parentElement; i++) {
      c = c.parentElement;
      if (/перейти|в корзину/.test(norm(c.innerText))) {
        c.setAttribute('data-rikz-card', '1');
        return c.innerText;
      }
    }
  }
  return null;
}
"""

# Помечает кнопку «Пройти» (с плюсом) в карточке свободного сеанса, при условии:
#  * в карточке сеанса указан нужный предмет и язык теста, свободных мест не 0;
#  * сама карточка лежит в блоке именно нужного пункта тестирования.
JS_MARK_ADD = """
(a) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const p = norm(a.point), subj = norm(a.subject), lg = norm(a.lang);
  const btns = [...document.querySelectorAll('button, a, input[type=button], input[type=submit], [role=button]')]
    .filter(b => /^\\+?\\s*пройти$/.test(norm(b.innerText || b.value)));
  for (const b of btns) {
    // 1) карточка сеанса: первый предок, где написано «Учебный предмет»
    let c = b, sess = null;
    for (let i = 0; i < 8 && c.parentElement; i++) {
      c = c.parentElement;
      const t = norm(c.innerText);
      if (t.includes('учебный предмет')) { sess = t; break; }
    }
    if (!sess && a.strict) continue;
    if (sess) {
      if (!sess.includes(subj)) continue;
      if (lg && sess.includes('язык теста') && !sess.includes('язык теста: ' + lg)) continue;
      const m = sess.match(/свободно мест:?\\s*(\\d+)/);
      if (m && Number(m[1]) === 0) continue;
    }
    // 2) блок пункта: предок, содержащий название пункта (и только один «Тел. для справок»)
    c = b;
    for (let i = 0; i < 12 && c.parentElement; i++) {
      c = c.parentElement;
      const t = norm(c.innerText);
      if (t.includes(p)) {
        const phones = (t.match(/тел\\. для справок/g) || []).length;
        if (phones <= 1) { b.setAttribute('data-rikz-add', '1'); return true; }
        break;
      }
    }
  }
  return false;
}
"""


# Рисует красную рамку вокруг блока нужного пункта (для скриншота «где ищу кнопку»).
JS_OUTLINE = """
(point) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const p = norm(point), ph = 'тел. для справок';
  const ok = e => !['SELECT','OPTION'].includes(e.tagName) && !e.closest('select')
                  && norm(e.innerText).includes(p) && norm(e.innerText).includes(ph);
  const all = [...document.querySelectorAll('body *')].filter(ok);
  const leaf = all.find(e => ![...e.children].some(ok));
  if (!leaf) return false;
  let c = leaf;
  while (c.parentElement && c.parentElement !== document.body) {
    const par = c.parentElement, t = norm(par.innerText);
    if ((t.match(/тел\\. для справок/g) || []).length > 1) break;
    if (par.querySelector('select') || t.includes('найти сеанс тестирования')) break;
    c = par;
  }
  c.style.outline = '4px dashed red';
  c.style.outlineOffset = '-4px';
  c.scrollIntoView({block: 'center'});
  return true;
}
"""
JS_FILTERS = """
() => {
  const out = [];
  const add = t => { t = (t || '').replace(/\\s+/g, ' ').trim(); if (t && !out.includes(t)) out.push(t); };
  document.querySelectorAll('select').forEach(x => add((x.options[x.selectedIndex] || {}).text));
  document.querySelectorAll('input').forEach(i => {
    if (!['hidden', 'password', 'checkbox', 'radio'].includes(i.type)) add(i.value);
  });
  document.querySelectorAll('[class*=selection], [role=combobox]').forEach(e => add(e.innerText));
  return out;
}
"""
JS_MARK_DATE = """
() => {
  const ins = [...document.querySelectorAll('input')].filter(i => i.offsetParent !== null && i.type !== 'password');
  for (const i of ins) {
    let c = i, txt = (i.placeholder || '') + ' ' + (i.getAttribute('aria-label') || '') + ' ' + i.value;
    for (let k = 0; k < 3 && c.parentElement; k++) { c = c.parentElement; txt += ' ' + (c.innerText || ''); }
    if (/выберите дату|\\d{2}\\.\\d{2}\\.\\d{4}/i.test(txt) && !/язык|област|пункт/i.test((i.getAttribute('aria-label') || '') + (i.placeholder || ''))) {
      i.setAttribute('data-rikz-date', '1'); return true;
    }
  }
  return false;
}
"""

# Страница нарисована: видна форма входа ИЛИ содержимое кабинета.
JS_READY = """
() => {
  const pw = document.querySelector('input[type=password]');
  if (pw && pw.offsetParent !== null) return true;
  return /нет личного кабинета|доступных сеансов|перейти|модул/i.test(document.body.innerText);
}
"""
JS_NO_LOGIN_FORM = """
() => { const pw = document.querySelector('input[type=password]');
        return !(pw && pw.offsetParent !== null); }
"""


async def _idle(page, timeout: int = 5000):
    """Короткое необязательное ожидание: у сайта могут идти фоновые запросы,
    и «сеть затихла» может не наступить никогда — это не ошибка."""
    try:
        await page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


async def _accept_cookies(page):
    cookie = page.get_by_text(re.compile(r"^\s*принять\s*$", re.I))
    if await cookie.count():
        try:
            await cookie.first.click(timeout=3000)
            await page.wait_for_timeout(500)
        except Exception:
            pass


async def _click(locator):
    """Обычный клик; если кнопку что-то перекрывает (баннер, нижняя панель) —
    нажимаем напрямую через DOM."""
    try:
        await locator.click(timeout=8000)
    except Exception:
        log.warning("обычный клик не прошёл, нажимаю через DOM")
        await locator.evaluate("e => e.click()")


async def _open(page, url: str):
    """Открывает страницу, ждёт отрисовки (сайт строит интерфейс скриптом)
    и принимает баннер cookie, если он есть."""
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        await page.wait_for_function(JS_READY, timeout=45000)
    except Exception:
        log.warning("страница %s так и не отрисовалась за 45 с", url)
    await _accept_cookies(page)


async def _is_login_page(page) -> bool:
    pwd = page.locator("input[type=password]")
    if await pwd.count() > 0 and await pwd.first.is_visible():
        return True
    body = await page.inner_text("body")
    return "нет личного кабинета" in body.lower()


async def _login(page, cfg: Cfg):
    login, password = cfg.login, cfg.password
    await _open(page, BASE)
    if not await _is_login_page(page):
        return
    # По умолчанию открыта вкладка «Электронной почте»; кликаем на всякий случай.
    tab = page.get_by_text(re.compile(r"^\s*электронной\s+почте\s*$", re.I))
    if await tab.count():
        await tab.first.click()
    user = page.locator(
        "input[type=email], input[name*=mail i], input[type=text], input[type=tel]"
    ).first
    await user.fill(login)
    await page.locator("input[type=password]").first.fill(password)
    await page.get_by_text(re.compile(r"^\s*войти\s*$", re.I)).first.click()
    try:
        await page.wait_for_function(JS_NO_LOGIN_FORM, timeout=15000)
    except Exception:
        pass
    await _idle(page)
    await page.wait_for_timeout(1000)
    if await _is_login_page(page):
        raise LoginError("после нажатия «Войти» форма входа осталась на месте")


async def _pick_native(page, wanted: str) -> bool:
    """Обычный <select>. Возвращает True, если нашёл такой пункт и выбрал."""
    w = wanted.lower()
    for sel in await page.locator("select").all():
        for opt in await sel.locator("option").all_inner_texts():
            if w in opt.lower():
                cur = await sel.evaluate("e => (e.options[e.selectedIndex] || {}).text || ''")
                if w not in cur.lower():
                    await sel.select_option(label=opt)
                    await _idle(page)
                    await page.wait_for_timeout(800)
                return True
    return False


JS_FIELD = """
(label) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const L = norm(label);
  const others = ['выберите язык теста', 'выберите область', 'пункт тестирования', 'найти сеанс'].filter(x => x !== L);
  const vis = e => { const q = e.getBoundingClientRect(), st = getComputedStyle(e);
                     return q.width > 0 && q.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const all = [...document.querySelectorAll('body *')].filter(e => vis(e) && e.children.length === 0);
  let leaf = all.find(e => norm(e.textContent) === L) || all.find(e => norm(e.textContent).startsWith(L));
  if (!leaf) return null;
  leaf.scrollIntoView({block: 'nearest'});
  let c = leaf;
  for (let i = 0; i < 8 && c.parentElement; i++) {
    const p = c.parentElement, q = p.getBoundingClientRect();
    if (q.width > 420 || q.height > 120) break;
    const t = norm(p.innerText);
    if (others.some(x => t.includes(x))) break;
    c = p;
  }
  const r = c.getBoundingClientRect();
  const root = leaf.closest('mat-form-field, .mat-mdc-form-field, .form-group') || c;
  const disabled = /disabled/.test(root.className || '') ||
    !!root.querySelector('.mat-mdc-select-disabled, [aria-disabled="true"], select:disabled, input:disabled');
  return {x: r.left, y: r.top, w: r.width, h: r.height, text: norm(c.innerText), disabled,
          html: c.outerHTML.slice(0, 400)};
}
"""

# Ищет варианты списка прямо под полем (по координатам, чтобы не спутать со списком соседнего поля).
JS_OPTIONS = """
(a) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  document.querySelectorAll('[data-rikz-opt]').forEach(e => e.removeAttribute('data-rikz-opt'));
  const r = a.rect, w = norm(a.wanted);
  const vis = e => { const q = e.getBoundingClientRect(), st = getComputedStyle(e);
                     return q.width > 0 && q.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  // список может открыться и вниз, и ВВЕРХ от поля — смотрим только на выравнивание по левому краю
  const inCol = e => { const q = e.getBoundingClientRect();
                       return q.left >= r.x - 14 && q.left <= r.x + r.w * 0.6; };
  const SEL = '[role=option], [role=menuitem], .v-list-item, .q-item, mat-option, .mat-mdc-option, ' +
              '.select2-results__option, [role=listbox] li, .dropdown-item, .menu-item, ul li';
  // Angular Material рисует список в .cdk-overlay-container — берём варианты оттуда
  const ov = document.querySelector('.cdk-overlay-container');
  let cand = ov ? [...ov.querySelectorAll(SEL)].filter(e => vis(e) && norm(e.innerText)) : [];
  if (!cand.length)
    cand = [...document.querySelectorAll(SEL)].filter(e => vis(e) && inCol(e) && norm(e.innerText));
  if (!cand.length)  // запасной вариант: любые видимые «листовые» элементы с текстом под полем
    cand = [...document.querySelectorAll('body *')].filter(e => vis(e) && inCol(e) && e.children.length === 0 && norm(e.textContent) && e.closest('.cdk-overlay-container, [role=listbox]'));
  const texts = cand.map(e => norm(e.innerText || e.textContent));
  const hit = cand.filter(e => norm(e.innerText || e.textContent).includes(w)).map(e => {
    const t = norm(e.innerText || e.textContent), q = e.getBoundingClientRect();
    return {e, score: (t === w ? 0 : t.startsWith(w) ? 1 : 2) * 1e9 + q.width * q.height};
  }).sort((x, y) => x.score - y.score);
  if (hit.length) { hit[0].e.setAttribute('data-rikz-opt', '1'); }
  return {texts, marked: hit.length > 0};
}
"""


async def _wait_enabled(page, label: str, timeout: float = 25.0) -> bool:
    """Поле «Пункт тестирования» блокируется, пока сайт подгружает список (или если
    для выбранной даты пунктов нет). Ждём, пока оно станет активным."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        f = await page.evaluate(JS_FIELD, label)
        if f and not f.get("disabled"):
            return True
        await page.wait_for_timeout(1000)
    return False


async def _clear_date(page) -> bool:
    """Если сайт сам подставил дату (например, сегодняшнюю) и из-за неё список пунктов
    заблокирован — очищаем поле даты."""
    if not await page.evaluate(JS_MARK_DATE):
        return False
    inp = page.locator('[data-rikz-date="1"]').first
    try:
        await inp.fill("", timeout=3000)
    except Exception:
        try:
            await inp.click(timeout=3000)
            await page.keyboard.press("Control+a")
            await page.keyboard.press("Backspace")
        except Exception:
            return False
    await page.keyboard.press("Tab")
    await _idle(page)
    await page.wait_for_timeout(1000)
    log.warning("поле даты очищено, потому что список пунктов был заблокирован")
    return True


async def _pick_custom(page, cfg: Cfg, label: str, wanted: str) -> str | None:
    """Выбирает значение в кастомном (не <select>) списке.
    Поле находим по подписи и кликаем по его координатам; варианты ищем только под этим полем.
    None = успех, иначе описание ошибки."""
    w = wanted.lower()
    last_texts: list[str] = []
    last_field = None
    if not await _wait_enabled(page, label, 25):
        if label == "Пункт тестирования" and not cfg.date and await _clear_date(page):
            await _wait_enabled(page, label, 20)
    for attempt in range(8):
        field = await page.evaluate(JS_FIELD, label)
        if not field:
            return f"не нашёл поле «{label}» на странице"
        last_field = field
        if w in field["text"]:
            return None  # уже выбрано
        await page.keyboard.press("Escape")  # закрыть всё открытое, чтобы клик не «переключил» список
        await page.wait_for_timeout(500)
        field = await page.evaluate(JS_FIELD, label) or field
        # чётные попытки — клик в середину поля, нечётные — по стрелке справа
        x = field["x"] + (field["w"] / 2 if attempt % 2 == 0 else max(field["w"] - 18, 5))
        y = field["y"] + field["h"] / 2
        await page.mouse.click(x, y)
        for _ in range(8):  # список может подгружаться с сервера
            await page.wait_for_timeout(600)
            res = await page.evaluate(JS_OPTIONS, {"rect": field, "wanted": wanted})
            last_texts = res["texts"]
            if res["marked"]:
                await _click(page.locator('[data-rikz-opt="1"]').first)
                await _idle(page)
                await page.wait_for_timeout(1200)
                now = await page.evaluate(JS_FIELD, label)
                if now and w in now["text"]:
                    return None
                log.warning("клик по «%s» не закрепился (поле: %s)", wanted, now and now["text"])
                break
    seen = "; ".join(t[:60] for t in last_texts[:12]) or "ничего не открылось"
    log.warning("HTML поля «%s»: %s", label, (last_field or {}).get("html", ""))
    blocked = " Поле заблокировано (серое)." if (last_field or {}).get("disabled") else ""
    return f"не смог выбрать «{wanted}» в поле «{label}».{blocked} Под полем вижу: {seen}."


async def _pick(page, cfg: Cfg, label: str, wanted: str) -> str | None:
    if not wanted:
        return None
    if await _pick_native(page, wanted):
        return None
    return await _pick_custom(page, cfg, label, wanted)


async def _set_date(page, value: str):
    if not value:
        return
    if not await page.evaluate(JS_MARK_DATE):
        log.warning("поле даты не нашёл")
        return
    inp = page.locator('[data-rikz-date="1"]').first
    try:
        await inp.fill(value, timeout=3000)
        await page.keyboard.press("Enter")
    except Exception:
        # поле только для чтения — открываем календарь и жмём число
        try:
            await _click(inp)
            day = str(int(value.split(".")[0]))
            await page.get_by_role("button", name=re.compile(rf"^\s*{day}\s*$")).locator("visible=true").last.click(timeout=3000)
        except Exception:
            log.warning("не удалось выставить дату %s", value)
    await _idle(page)
    await page.wait_for_timeout(1000)


JS_BUSY = """
() => {
  const vis = e => { const q = e.getBoundingClientRect(), st = getComputedStyle(e);
                     return q.width > 0 && q.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const sel = 'mat-spinner, mat-progress-spinner, mat-progress-bar, .mat-mdc-progress-spinner, ' +
              '[role=progressbar], [aria-busy=true], [class*=spinner], [class*=loader], [class*=loading], ' +
              '[class*=preloader], .cdk-overlay-backdrop-showing';
  return [...document.querySelectorAll(sel)].some(vis);
}
"""


async def _wait_loaded(page, timeout: float = 60.0):
    """Ждём, пока исчезнет спиннер загрузки и текст страницы перестанет меняться
    (минимум ~2 с покоя подряд)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    last, calm = None, 0
    while loop.time() < end:
        busy = await page.evaluate(JS_BUSY)
        txt = await page.evaluate("() => document.body.innerText.length")
        if not busy and txt == last:
            calm += 1
            if calm >= 4:  # 4 проверки по 0.5 с подряд без спиннера и изменений
                return
        else:
            calm = 0
        last = txt
        await page.wait_for_timeout(500)
    log.warning("страница не успокоилась за %s с", timeout)


async def _search(page):
    """Жмём «Найти сеанс тестирования» (тёмный блок слева от фильтров): только после этого
    на странице появляются сеансы с кнопкой «Пройти»."""
    btn = page.get_by_text(re.compile(r"^\s*найти сеанс тестирования\s*$", re.I)).locator("visible=true").first
    if not await btn.count():
        log.warning("кнопку «Найти сеанс тестирования» не нашёл")
        return
    await _click(btn)
    await page.wait_for_timeout(1000)  # даём спиннеру появиться
    await _wait_loaded(page)


async def _scroll_top(page):
    """Сайт может скроллиться не окном, а внутренним контейнером — сбрасываем все."""
    await page.evaluate(
        "() => { window.scrollTo(0, 0);"
        " document.querySelectorAll('*').forEach(e => { if (e.scrollTop) e.scrollTop = 0; }); }"
    )


async def _scroll_all(page):
    """Прокручиваем вниз и обратно, чтобы подгрузились ленивые карточки сеансов."""
    for _ in range(8):
        await page.mouse.wheel(0, 1400)
        await page.wait_for_timeout(350)
    await _scroll_top(page)
    await page.wait_for_timeout(300)


LOGIN_SENTINEL = "__login__"


async def _find_card(page, cfg: Cfg):
    """Карточки подгружаются скриптом, на медленном сервере — долго.
    Ищем до 30 с, затем один раз перезагружаем страницу и ищем снова."""
    for attempt in range(2):
        for _ in range(30):
            card = await page.evaluate(JS_FIND_CARD, cfg.subject)
            if card is not None:
                return card
            if await _is_login_page(page):
                return LOGIN_SENTINEL  # сессия не открыта — нужно войти
            await page.wait_for_timeout(1000)
        if attempt == 0:
            log.warning("карточка не появилась за 30 с, перезагружаю страницу")
            await _open(page, MODULE_URL)
    return None


async def cycle(page: Page, cfg: Cfg, shot: bool = False) -> Result:
    await _open(page, MODULE_URL)
    if await _is_login_page(page):
        await _login(page, cfg)
        await _open(page, MODULE_URL)
        if await _is_login_page(page):
            raise LoginError("не удалось войти")

    try:  # карточки предметов подгружаются после первой отрисовки
        await page.wait_for_function(
            "s => document.body.innerText.toLowerCase().includes(s)", cfg.subject.lower(), timeout=15000
        )
    except Exception:
        pass
    card = await _find_card(page, cfg)
    if card == LOGIN_SENTINEL:
        await _login(page, cfg)
        await _open(page, MODULE_URL)
        card = await _find_card(page, cfg)
        if card == LOGIN_SENTINEL:
            raise LoginError("после входа снова показывается форма входа")
    if card is None:
        return Result("unknown", f"не нашёл карточку «{cfg.subject}» на {MODULE_URL}",
                      await page.screenshot(full_page=True))
    m = re.search(r"Доступных сеансов[^:]*:\s*(\d+)", card, re.I)
    if not m:
        return Result("unknown", "в карточке предмета нет счётчика «Доступных сеансов» "
                                 "(предмет не оплачен?)", await page.screenshot(full_page=True))
    if int(m.group(1)) == 0:
        return Result("already", "доступных сеансов 0 — запись уже оформлена")

    await _click(page.locator('[data-rikz-card="1"]').get_by_text(re.compile(r"Перейти", re.I)).first)
    await _idle(page)
    try:  # страница выбора сеанса тоже рисуется скриптом
        await page.wait_for_function(
            "() => /найти сеанс|выберите|пункт/i.test(document.body.innerText)", timeout=15000
        )
    except Exception:
        pass
    await page.wait_for_timeout(1000)
    await _accept_cookies(page)
    # Сначала вводим данные: язык -> область -> пункт (-> дата), и только потом ищем «Пройти».
    for label, wanted in (("Выберите язык теста", cfg.lang),
                          ("Выберите область", cfg.region),
                          ("Пункт тестирования", cfg.point)):
        err = await _pick(page, cfg, label, wanted)
        if err:
            return Result("unknown", err, await page.screenshot(full_page=True))
    await _set_date(page, cfg.date)
    await _search(page)
    await _scroll_all(page)
    await _wait_loaded(page, 20)

    if not await page.evaluate(JS_MARK_ADD, {"point": cfg.point, "subject": cfg.subject, "lang": cfg.lang, "strict": cfg.auto_book}):
        png, caption = None, ""
        if shot:  # скриншот с рамкой вокруг блока, где ищем кнопку
            await _scroll_top(page)
            outlined = await page.evaluate(JS_OUTLINE, cfg.point)  # внутри — scrollIntoView по центру
            await page.wait_for_timeout(500)
            chosen = await page.evaluate(JS_FILTERS)
            caption = ("Выбрано: " + " | ".join(chosen) if chosen else "Выбранные фильтры не определил") + \
                      ("\nКрасная рамка — блок, где ищу кнопку «Пройти»." if outlined else
                       "\nБлок нужного пункта на странице не нашёл.")
            png = await page.screenshot(full_page=True)
        return Result("none", "свободных сеансов с кнопкой «Пройти» в нужном пункте нет", png, caption)

    png_before = await page.screenshot(full_page=True)
    if not cfg.auto_book:
        return Result("found", "в нужном пункте появился сеанс с кнопкой «Пройти»", png_before)

    await _click(page.locator('[data-rikz-add="1"]').first)
    await _idle(page)
    await page.wait_for_timeout(2500)
    png_after = await page.screenshot(full_page=True)

    # Проверяем результат по счётчику на странице модуля: после записи он должен стать 0.
    await _open(page, MODULE_URL)
    card = await _find_card(page, cfg)
    m = re.search(r"Доступных сеансов[^:]*:\s*(\d+)", card or "", re.I)
    if m and int(m.group(1)) == 0:
        return Result("booked", "нажал «Пройти», счётчик доступных сеансов стал 0", png_after)
    return Result("clicked", "нажал «Пройти», но запись не подтверждена (счётчик не стал 0)", png_after)



def parse_counter(card: str | None) -> int | None:
    m = re.search(r"Доступных сеансов[^:]*:\s*(\d+)", card or "", re.I)
    return int(m.group(1)) if m else None


async def check_login(page: Page, cfg: Cfg) -> None:
    """Входит в кабинет. Бросает LoginError, если вход не удался."""
    await _open(page, MODULE_URL)
    if await _is_login_page(page):
        await _login(page, cfg)
        await _open(page, MODULE_URL)
        if await _is_login_page(page):
            raise LoginError("не удалось войти (проверьте логин и пароль)")


async def probe(page: Page, cfg: Cfg) -> tuple[str, str, bytes | None]:
    """Быстрая проверка новой задачи: есть ли карточка предмета и сколько сеансов доступно.
    Возвращает (status, info, png): status = ok | nocard | nocounter."""
    await check_login(page, cfg)
    try:
        await page.wait_for_function(
            "s => document.body.innerText.toLowerCase().includes(s)", cfg.subject.lower(), timeout=15000
        )
    except Exception:
        pass
    card = await _find_card(page, cfg)
    if card is None or card == LOGIN_SENTINEL:
        return "nocard", f"не нашёл предмет «{cfg.subject}» в кабинете", await page.screenshot(full_page=True)
    n = parse_counter(card)
    if n is None:
        return "nocounter", "у предмета нет счётчика «Доступных сеансов» (возможно, не оплачен)", None
    return "ok", f"доступных сеансов: {n}", None


# --- список пунктов тестирования для выбора кнопками -------------------------------
# Варианты выпадающего списка под полем (оригинальный регистр, без фильтра по тексту).
JS_LIST_OPTIONS = """
(a) => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const r = a.rect;
  const vis = e => { const q = e.getBoundingClientRect(), st = getComputedStyle(e);
                     return q.width > 0 && q.height > 0 && st.visibility !== 'hidden' && st.display !== 'none'; };
  const inCol = e => { const q = e.getBoundingClientRect();
                       return q.left >= r.x - 14 && q.left <= r.x + r.w * 0.6; };
  const SEL = '[role=option], [role=menuitem], .v-list-item, .q-item, mat-option, .mat-mdc-option, ' +
              '.select2-results__option, [role=listbox] li, .dropdown-item, .menu-item, ul li';
  const ov = document.querySelector('.cdk-overlay-container');
  let cand = ov ? [...ov.querySelectorAll(SEL)].filter(e => vis(e) && norm(e.innerText)) : [];
  if (!cand.length)
    cand = [...document.querySelectorAll(SEL)].filter(e => vis(e) && inCol(e) && norm(e.innerText));
  if (!cand.length)
    cand = [...document.querySelectorAll('body *')].filter(e => vis(e) && inCol(e) && e.children.length === 0
             && norm(e.textContent) && e.closest('.cdk-overlay-container, [role=listbox]'));
  return cand.map(e => norm(e.innerText || e.textContent));
}
"""

# Прокручивает открытый выпадающий список вниз (если список «ленивый»). True = было куда крутить.
JS_SCROLL_LIST = """
() => {
  const panels = [...document.querySelectorAll(
    '.cdk-overlay-container [role=listbox], .cdk-overlay-container .mat-mdc-select-panel, ' +
    '.cdk-overlay-container .mat-mdc-autocomplete-panel, [role=listbox], .dropdown-menu, .select2-results__options')]
    .filter(e => e.scrollHeight > e.clientHeight + 4);
  let moved = false;
  for (const p of panels) {
    const before = p.scrollTop;
    p.scrollTop = before + p.clientHeight - 10;
    if (p.scrollTop !== before) moved = true;
  }
  return moved;
}
"""

# Обычный <select> «Пункт тестирования»: берём тот, рядом с которым есть эта подпись.
JS_NATIVE_POINTS = """
() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const leaf = [...document.querySelectorAll('body *')].find(
    e => e.children.length === 0 && /^пункт тестирования/i.test(norm(e.textContent)));
  let sel = null;
  if (leaf) {
    let c = leaf;
    for (let i = 0; i < 6 && c.parentElement && !sel; i++) { c = c.parentElement; sel = c.querySelector('select'); }
  }
  if (!sel) return null;
  return [...sel.options].map(o => norm(o.text)).filter(Boolean);
}
"""

_PLACEHOLDERS = re.compile(r"^(выберите|пункт тестирования|не выбран|—|-)", re.I)


def _clean_points(items: list[str]) -> list[str]:
    out: list[str] = []
    for t in items:
        t = re.sub(r"\s+", " ", t).strip()
        if not t or len(t) > 200 or _PLACEHOLDERS.match(t) or t in out:
            continue
        out.append(t)
    return out


async def list_points(page: Page, cfg: Cfg) -> tuple[list[str], str | None]:
    """Возвращает (список пунктов, ошибка). Идёт тем же путём, что и cycle(), до поля «Пункт тестирования»,
    но вместо выбора пункта читает варианты выпадающего списка."""
    await check_login(page, cfg)
    try:
        await page.wait_for_function(
            "s => document.body.innerText.toLowerCase().includes(s)", cfg.subject.lower(), timeout=15000)
    except Exception:
        pass
    card = await _find_card(page, cfg)
    if card is None or card == LOGIN_SENTINEL:
        return [], f"не нашёл предмет «{cfg.subject}» в кабинете"
    await _click(page.locator('[data-rikz-card="1"]').get_by_text(re.compile(r"Перейти", re.I)).first)
    await _idle(page)
    try:
        await page.wait_for_function(
            "() => /найти сеанс|выберите|пункт/i.test(document.body.innerText)", timeout=15000)
    except Exception:
        pass
    await page.wait_for_timeout(1000)
    await _accept_cookies(page)
    for label, wanted in (("Выберите язык теста", cfg.lang), ("Выберите область", cfg.region)):
        err = await _pick(page, cfg, label, wanted)
        if err:
            return [], err

    native = await page.evaluate(JS_NATIVE_POINTS)
    if native:
        pts = _clean_points(native)
        return (pts, None) if pts else ([], "в списке пунктов пусто")

    label = "Пункт тестирования"
    if not await _wait_enabled(page, label, 25):
        if await _clear_date(page):
            await _wait_enabled(page, label, 20)
    for attempt in range(6):
        field = await page.evaluate(JS_FIELD, label)
        if not field:
            return [], f"не нашёл поле «{label}» на странице"
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(500)
        field = await page.evaluate(JS_FIELD, label) or field
        x = field["x"] + (field["w"] / 2 if attempt % 2 == 0 else max(field["w"] - 18, 5))
        await page.mouse.click(x, field["y"] + field["h"] / 2)
        found: list[str] = []
        for _ in range(8):  # список может подгружаться с сервера
            await page.wait_for_timeout(600)
            found = _clean_points(await page.evaluate(JS_LIST_OPTIONS, {"rect": field}))
            if found:
                break
        if not found:
            continue
        for _ in range(15):  # длинный список может подгружаться при прокрутке
            if not await page.evaluate(JS_SCROLL_LIST):
                break
            await page.wait_for_timeout(400)
            more = _clean_points(await page.evaluate(JS_LIST_OPTIONS, {"rect": field}))
            new = [m for m in more if m not in found]
            if not new:
                break
            found += new
        await page.keyboard.press("Escape")
        return found, None
    return [], "не удалось открыть список пунктов (поле пустое или заблокировано)"
