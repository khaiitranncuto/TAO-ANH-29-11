"""Playwright-owned Flow task. Never fall back to a second submit engine."""
from pathlib import Path
import json
import re
import time
import uuid


def dom_source(resource_dir):
    # Share the audited DOM/settings implementation with the extension; do not
    # install its message listeners, heartbeat or Chrome debugger transport.
    source = (Path(resource_dir) / 'flow_extension' / 'flow-content.js').read_text(encoding='utf-8')
    core = source[source.index('  const visible ='):source.index('  chrome.runtime.onMessage.addListener')]
    return '''(() => {
      if(window.__toolDirectDom) return;
      const pending=[], replies=new Map(); let sequence=0;
      function nativeRequest(type,payload){return new Promise(resolve=>{
        const id=++sequence; replies.set(id,resolve); pending.push({id,type,payload});
      });}
    ''' + core + '''
      window.__toolDirectDom={snapshot,configureSettings,findPromptBox,
        drain:()=>pending.splice(0),
        reply:(id,result)=>{const resolve=replies.get(id);replies.delete(id);resolve?.(result)},
        invalidate:()=>{configuredSettings=''}, menuOpen:()=>!!settingMenu()};
    })()'''


def snapshot(page):
    return page.evaluate('() => window.__toolDirectDom.snapshot()')


def configure(page, settings, check_stop):
    """Service DOM requests with real Playwright input; no exposed bindings."""
    for attempt in range(2):
        page.evaluate('''settings=>{
          const dom=window.__toolDirectDom; dom.result=null;
          dom.configureSettings(settings).then(value=>dom.result={ok:true,value},
            error=>dom.result={ok:false,error:String(error.message||error)});
        }''', settings)
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            check_stop()
            for request in page.evaluate('() => window.__toolDirectDom.drain()'):
                try:
                    if request['type'] == 'FLOW_NATIVE_CLICK':
                        point = request['payload']['point']
                        page.mouse.click(point['x'], point['y'])
                    elif request['type'] == 'FLOW_NATIVE_ESCAPE':
                        page.keyboard.press('Escape')
                    else:
                        raise RuntimeError('Unknown settings action')
                    result = {'ok': True}
                except Exception as exc:
                    result = {'ok': False, 'detail': str(exc)}
                page.evaluate('r=>window.__toolDirectDom.reply(r.id,r.result)', {'id': request['id'], 'result': result})
            result = page.evaluate('() => window.__toolDirectDom.result')
            if result:
                if result['ok']:
                    return result['value']
                if attempt:
                    raise RuntimeError('FLOW_SETTINGS_FAILED: ' + result['error'])
                for _ in range(3):
                    if not page.evaluate('() => window.__toolDirectDom.menuOpen()'):
                        break
                    check_stop()
                    page.keyboard.press('Escape')
                    page.wait_for_timeout(180)
                page.evaluate('() => window.__toolDirectDom.invalidate()')
                break
            page.wait_for_timeout(100)
        else:
            # The still-running settings promise must never race a new task.
            raise RuntimeError('FLOW_SETTINGS_TIMEOUT: menu chưa hoàn tất; cần kiểm tra phiên')


def validate_snapshot(state):
    return (isinstance(state, dict) and isinstance(state.get('results'), list)
            and isinstance(state.get('sourceWarnings'), list) and isinstance(state.get('cards'), list))


def new_warning(before, current):
    from collections import Counter
    counts = Counter(before.get('sourceWarnings', []))
    for warning in current.get('activeSourceWarnings', []):
        return warning
    for warning in current.get('sourceWarnings', []):
        if counts[warning]:
            counts[warning] -= 1
        else:
            return warning
    return ''


def attach_character_references(page, paths, check_stop):
    """Replace composer ingredients and verify each selected upload before submission."""
    paths = list(dict.fromkeys(str(Path(path).resolve()) for path in paths))
    for path in paths:
        if not Path(path).is_file():
            raise RuntimeError('Không tìm thấy ảnh tham chiếu nhân vật: ' + Path(path).name)
    composer = page.locator('flow-base-prompt-box:visible').last
    chips = composer.locator('flow-ingredient-bar flow-ingredient-chip')
    if chips.count():
        composer.locator('button.clear-button').click(timeout=5000)
        chips.first.wait_for(state='detached', timeout=10000)
    if not paths:
        return
    trigger = composer.locator('flow-add-menu button')
    menu = page.locator('.add-menu-popover-container')
    search = menu.locator('input.search-input')
    selected_sources = []
    for path in paths:
        check_stop()
        trigger.click(timeout=10000)
        filename = Path(path).name
        search.fill(filename)
        page.wait_for_timeout(600)
        option = menu.get_by_role('option').filter(has_text=filename)
        if option.count() == 0:
            with page.expect_file_chooser(timeout=10000) as chooser:
                menu.get_by_role('button', name=re.compile(
                    r'Upload media|Upload image|Tải nội dung nghe nhìn lên|Tải ảnh lên', re.I)).click()
            chooser.value.set_files(path)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                check_stop()
                if option.count() == 1 and option.locator('img').count():
                    break
                page.wait_for_timeout(500)
            else:
                raise RuntimeError('Flow chưa tải xong ảnh tham chiếu: ' + filename)
        if option.count() != 1:
            raise RuntimeError('Không xác định được ảnh tham chiếu trong Flow: ' + filename)
        source = option.locator('img').get_attribute('src')
        if not source:
            raise RuntimeError('Ảnh tham chiếu chưa sẵn sàng: ' + filename)
        selected_sources.append(source.split('=s')[0])
        if option.get_attribute('aria-selected') != 'true':
            option.click()
        page.wait_for_timeout(200)
        if menu.is_visible():
            add = menu.get_by_role('button', name=re.compile(r'^(Add to prompt|Thêm vào câu lệnh)$', re.I))
            try:
                add.click(timeout=10000)
            except Exception:
                if menu.is_visible():
                    raise
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        check_stop()
        sources = chips.locator('img').evaluate_all('(es)=>es.map(e=>e.src.split("=s")[0])')
        busy = chips.locator('[aria-busy="true"]').count()
        if len(sources) == len(paths) and sorted(sources) == sorted(selected_sources) and not busy:
            return
        page.wait_for_timeout(300)
    raise RuntimeError('Flow chưa gắn đúng ảnh tham chiếu vào câu lệnh')


def run_task(controller, prompt, settings, expected_count, resource_dir, check_stop,
             error_type, dispatch_lock, wait_slot, mark_dispatch, event, timeout=300, *,
             on_image_ready=None, reference_images=()):
    page = controller.page
    task_id = uuid.uuid4().hex
    submitted = False
    checking_submission = False
    try:
        page.evaluate(dom_source(resource_dir))
        event('configuring', task_id=task_id, page_url=page.url)
        configure(page, settings, check_stop)
        attach_character_references(page, reference_images, check_stop)
        before = snapshot(page)
        if not validate_snapshot(before):
            raise RuntimeError('Flow không trả snapshot hợp lệ trước Generate')
        if before.get('loginRequired') or before.get('verificationRequired'):
            kind = 'LOGIN_REQUIRED' if before.get('loginRequired') else 'HUMAN_REQUIRED'
            raise error_type('Flow yêu cầu đăng nhập/xác minh', kind, False, retry_safe=False)
        with dispatch_lock:
            wait_slot()
            check_stop()
            event('entering_prompt', task_id=task_id)
            boxes = page.locator('div.ProseMirror[contenteditable="true"], [contenteditable="true"][role="textbox"], textarea')
            editor = next((box for box in reversed(boxes.all()) if box.is_visible()), None)
            if editor is None:
                raise RuntimeError('Không tìm thấy ô nhập Flow')
            editor.fill(prompt)
            actual = editor.input_value() if editor.evaluate('(e)=>e.tagName==="TEXTAREA"') else editor.inner_text()
            normalize = lambda value: re.sub(r'\s+', ' ', value).strip()
            if normalize(actual) != normalize(prompt):
                raise RuntimeError('FLOW_PROMPT_MISMATCH: chưa nhập đủ prompt')
            event('prompt_entered', task_id=task_id)
            buttons = page.locator('button.generate-icon-button')
            button = next((item for item in buttons.all() if item.is_visible()), None)
            if button is None:
                button = page.get_by_role('button', name=re.compile(r'^(Generate|Create|Tạo|Tạo ảnh|Bắt đầu tạo|Gửi)$', re.I)).last
            event('waiting_generate_button', task_id=task_id)
            button.click(trial=True, timeout=15000)
            # Refresh the baseline immediately before the one allowed click.
            before = snapshot(page)
            if not validate_snapshot(before):
                raise RuntimeError('Flow thiếu dữ liệu trước submit')
            if before.get('loginRequired') or before.get('verificationRequired'):
                kind = 'LOGIN_REQUIRED' if before.get('loginRequired') else 'HUMAN_REQUIRED'
                raise error_type('Flow yêu cầu đăng nhập/xác minh', kind, False, retry_safe=False)
            check_stop()
            submitted = True  # a failed click response is ambiguous
            event('submission_intent', task_id=task_id)
            click_error = None
            try:
                button.click(timeout=15000)
            except Exception as exc:
                click_error = exc
            finally:
                mark_dispatch()
        if click_error is not None:
            checking_submission = True
            event('checking_submission', task_id=task_id, error=str(click_error))
            confirmation_deadline = time.monotonic() + 12
            while time.monotonic() < confirmation_deadline:
                check_stop()
                current = snapshot(page)
                if validate_snapshot(current) and (
                    (current.get('busy') and not before.get('busy'))
                    or set(current.get('resultKeys', [])) - set(before.get('resultKeys', []))
                    or set(current.get('errorKeys', [])) - set(before.get('errorKeys', []))
                    or new_warning(before, current)
                    or current.get('loginRequired') or current.get('verificationRequired')
                ):
                    break
                page.wait_for_timeout(500)
            else:
                raise error_type(
                    f'Chưa xác nhận được Flow đã nhận cú bấm Tạo: {click_error}',
                    'SUBMISSION_UNKNOWN', True, retry_safe=False,
                ) from click_error
            checking_submission = False
        event('monitoring', task_id=task_id)
        baseline_keys = set(before.get('resultKeys', []))
        baseline_errors = set(before.get('errorKeys', []))
        known_cards = {card['id'] for card in before['cards']}
        bound_cards, known_urls = set(), set()
        first_seen = {}
        offered_keys = set()
        ready_since = None
        error_since = None
        last_errors = ()
        warning = None
        warning_since = None
        started = time.monotonic()
        deadline = started + timeout
        while time.monotonic() < deadline + 120:
            check_stop()
            current = snapshot(page)
            if not validate_snapshot(current):
                raise error_type('Mất snapshot Flow sau Generate', 'AMBIGUOUS', True, retry_safe=False)
            if current.get('loginRequired') or current.get('verificationRequired'):
                kind = 'LOGIN_REQUIRED' if current.get('loginRequired') else 'HUMAN_REQUIRED'
                raise error_type('Flow yêu cầu đăng nhập/xác minh', kind, True, retry_safe=False)
            fresh = [item for item in current['results'] if item['key'] not in baseline_keys]
            # Bind only new cards or a replaced card carrying a known new URL.
            # Multiple unrelated candidates are ambiguous, never trim them to fit.
            for card in current['cards']:
                if card['id'] not in known_cards or any(url in known_urls for url in card.get('urls', [])):
                    bound_cards.add(card['id'])
            candidates = [item for item in fresh if item.get('cardId') in bound_cards]
            if len(fresh) <= expected_count:
                # Flow may reuse an old placeholder/card for the new media.
                for item in fresh:
                    if item.get('cardId'):
                        bound_cards.add(item['cardId'])
                candidates = fresh
            for item in candidates:
                known_urls.add(item.get('url'))
            if bound_cards:
                page.evaluate('''r=>{for(const e of document.querySelectorAll('[data-tool-card-id]'))
                  if(r.ids.includes(e.dataset.toolCardId))e.dataset.toolTaskId=r.task}''',
                  {'ids': list(bound_cards), 'task': task_id})
            now = time.monotonic()
            observed_warning = new_warning(before, current)
            if observed_warning and warning_since is None:
                warning = observed_warning
                warning_since = now
            keys = {item['key'] for item in candidates if not item.get('loading')}
            first_seen = {key: first_seen.get(key, now) for key in keys}
            stable = [item for item in candidates if item['key'] in first_seen and now-first_seen[item['key']] >= 10]
            if on_image_ready is not None and len(fresh) <= expected_count:
                for item in stable:
                    if item['key'] not in offered_keys and on_image_ready(item):
                        offered_keys.add(item['key'])
            if len(stable) == expected_count and len(fresh) == expected_count and not current.get('busy') and now-started >= 22:
                ready_since = ready_since or now
                if now-ready_since >= 9:
                    event('cards_ready', task_id=task_id, card_ids=sorted(bound_cards))
                    return stable
            else:
                ready_since = None
            if warning_since is not None:
                # A warning and a real output can arrive in the same snapshot.
                # Allow the submitted task to settle without clicking Generate again.
                grace = 40 if fresh or current.get('busy') else 5
                if now - warning_since >= grace:
                    raise error_type(warning, 'ABNORMAL_ACTIVITY', True, retry_safe=False)
                page.wait_for_timeout(1200)
                continue
            errors = tuple(sorted(set(current.get('errorKeys', [])) - baseline_errors))
            if errors != last_errors:
                last_errors, error_since = errors, now if errors else None
            if errors and not fresh and not current.get('busy') and error_since and now-error_since >= 25:
                detail = current.get('errors', ['Flow generation failed'])[0]
                kind = 'COOLDOWN' if re.search(r'quota|out of credits|usage limit|hết lượt', detail, re.I) else 'PROMPT'
                raise error_type(detail, kind, True, retry_safe=kind == 'PROMPT')
            if now >= deadline and not (current.get('busy') or fresh):
                break
            page.wait_for_timeout(1200)
        if warning is not None:
            raise error_type(warning, 'ABNORMAL_ACTIVITY', True, retry_safe=False)
        raise error_type('Hết thời gian theo dõi mà chưa xác nhận được kết quả Flow', 'AMBIGUOUS', True, retry_safe=False)
    except error_type:
        raise
    except Exception as exc:
        kind = 'SUBMISSION_UNKNOWN' if checking_submission else ('AMBIGUOUS' if submitted else 'TECHNICAL')
        raise error_type(str(exc), kind, submitted,
                         retry_safe=not submitted) from exc
