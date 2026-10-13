(() => {
  'use strict';
  const app = document.querySelector('[data-chat-app]');
  if (!app) return;
  const config = JSON.parse(document.getElementById('charm-config').textContent);
  const ar = document.documentElement.lang.startsWith('ar');
  const t = (en, arabic) => ar ? arabic : en;
  const $ = selector => app.querySelector(selector);
  const input = $('[data-chat-input]');
  const form = $('[data-chat-form]');
  const fileInput = $('[data-plan-input]');
  const send = $('[data-chat-send]');
  const main = $('.chat-main');
  const thread = $('[data-chat-thread]');
  const history = $('[data-chat-history]');
  const error = $('[data-chat-error]');
  const dialog = document.querySelector('[data-delete-dialog]');
  const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
  let projects = config.conversations;
  let current = null;
  let pending = [];
  let busy = false;
  let loading = 0;
  let deleteTarget = null;
  let dragDepth = 0;
  let mode = 'planning';
  let thinkingEnabled = false;
  try { thinkingEnabled = localStorage.getItem('charm-thinking') === 'on'; } catch (_) { /* Private browsing may block storage. */ }
  const number = new Intl.NumberFormat(ar ? 'ar-AE' : 'en-US');

  function renderThinkingToggle() {
    $('[data-thinking-toggle]').setAttribute('aria-pressed', String(thinkingEnabled));
  }

  function renderBalance(balance) {
    if (!balance) return;
    if (balance.unlimited) {
      $('[data-token-progress]').style.width = '0%';
      const progress = $('.chat-token-track');
      progress.setAttribute('aria-valuenow', '0');
      progress.setAttribute('aria-valuetext', t('Unlimited monthly allowance', 'رصيد شهري غير محدود'));
      $('[data-token-used]').textContent = number.format(balance.used_tokens);
      $('[data-token-cap]').textContent = t('Unlimited', 'غير محدود');
      $('[data-token-reset]').textContent = t('No monthly token limit.', 'لا يوجد حد شهري للرموز.');
      $('[data-token-hold]').hidden = true;
      return;
    }
    const percent = balance.cap_tokens ? Math.min(100, Math.round(100 * balance.used_tokens / balance.cap_tokens)) : 100;
    $('[data-token-progress]').style.width = `${percent}%`;
    const progress = $('.chat-token-track');
    progress.setAttribute('aria-valuenow', String(percent));
    progress.setAttribute('aria-valuetext', t(`${number.format(balance.used_tokens)} of ${number.format(balance.cap_tokens)} tokens used`, `${number.format(balance.used_tokens)} من ${number.format(balance.cap_tokens)} رمز مستخدم`));
    $('[data-token-used]').textContent = number.format(balance.used_tokens);
    $('[data-token-cap]').textContent = number.format(balance.cap_tokens);
    const reset = new Date(`${balance.resets_at}T00:00:00Z`).toLocaleDateString(ar ? 'ar-AE' : 'en-US', { day: 'numeric', month: 'short', timeZone: 'UTC' });
    $('[data-token-reset]').textContent = t(`Resets ${reset} (UTC). ${number.format(balance.remaining_tokens)} tokens left.`, `يُعاد التعيين ${reset} (UTC). ${number.format(balance.remaining_tokens)} رمز متبقٍ.`);
    const hold = $('[data-token-hold]');
    hold.hidden = !balance.held_tokens;
    hold.textContent = balance.held_tokens ? t(`${number.format(balance.held_tokens)} temporarily held after an unconfirmed request.`, `${number.format(balance.held_tokens)} رموز محجوزة مؤقتاً بعد طلب غير مؤكّد.`) : '';
  }

  function defaultNote() {
    return config.ai_configured
      ? t('Replies powered by DeepSeek · PDF analysis and quotations aren’t enabled yet.', 'الردود عبر DeepSeek · تحليل PDF وعروض الأسعار غير مفعّلة بعد.')
      : t('Design preview · DeepSeek connection pending.', 'معاينة التصميم · الاتصال بـ DeepSeek قيد الإعداد.');
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `#chat-${name}`);
    svg.setAttribute('aria-hidden', 'true');
    svg.append(use);
    return svg;
  }
  function report(text = '') {
    error.textContent = text;
    error.hidden = !text;
  }
  function updateSend() {
    send.disabled = busy || (!input.value.trim() && !pending.length);
    send.setAttribute('aria-busy', String(busy));
  }
  function setBusy(value) {
    busy = value;
    input.disabled = value;
    app.querySelectorAll('[data-new-chat], [data-agent-open], [data-agent-back], [data-choose-plan], [data-prompt], [data-request-reply], [data-thinking-toggle], .chat-history button, .chat-pending-files button').forEach(button => button.disabled = value);
    updateSend();
  }
  function resizeInput() {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 150)}px`;
    updateSend();
  }
  async function api(url, options = {}) {
    const response = await fetch(url, {
      ...options, credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrf, ...options.headers },
    });
    let data;
    try { data = await response.json(); } catch (_) { data = {}; }
    if (!response.ok) {
      throw new Error(data.error || (response.status === 403
        ? t('Your session changed. Reload this page and try again.', 'تغيّرت جلستك. أعد تحميل الصفحة وحاول مجدداً.')
        : t('Something went wrong. Please try again.', 'حدث خطأ. يرجى المحاولة مرة أخرى.')));
    }
    return data;
  }
  function fileCard(file, index) {
    const card = el(file.url ? 'a' : 'div', 'chat-file');
    if (file.url) { card.href = file.url; card.setAttribute('download', file.name); }
    const text = el('span', 'chat-file-text');
    text.append(el('strong', '', file.name));
    const size = file.size < 1024 * 1024 ? `${Math.max(1, Math.round(file.size / 1024))} KB` : `${(file.size / 1024 / 1024).toFixed(1)} MB`;
    text.append(el('small', '', `PDF · ${size}${file.pages ? ` · ${file.pages} ${t('pages', 'صفحة')}` : ''}`));
    text.append(el('small', '', file.url ? t('Stored · not analysed', 'محفوظ · لم يتم تحليله') : t('Ready to attach', 'جاهز للإرفاق')));
    card.append(icon('plan'), text);
    if (index !== undefined) {
      const remove = el('button', 'chat-icon-btn');
      remove.type = 'button';
      remove.setAttribute('aria-label', `${t('Remove', 'إزالة')} ${file.name}`);
      remove.append(icon('close'));
      remove.addEventListener('click', () => { pending.splice(index, 1); renderPending(); });
      card.append(remove);
    }
    return card;
  }
  function renderPending() {
    const holder = $('[data-pending-files]');
    holder.replaceChildren(...pending.map((file, index) => fileCard(file, index)));
    holder.hidden = !pending.length;
    updateSend();
  }
  function addFiles(files) {
    if (busy) return;
    report();
    for (const file of files) {
      if (!file.name.toLowerCase().endsWith('.pdf') || file.size > 10 * 1024 * 1024) {
        report(t('Choose a PDF up to 10 MB.', 'اختر ملف PDF بحجم لا يتجاوز 10 ميجابايت.'));
        continue;
      }
      if (pending.some(item => item.name === file.name && item.size === file.size && item.lastModified === file.lastModified)) continue;
      if (pending.length >= 3) {
        report(t('You can attach up to 3 plans per message.', 'يمكن إرفاق 3 مخططات كحد أقصى لكل رسالة.'));
        break;
      }
      pending.push(file);
    }
    renderPending();
    input.focus();
  }
  function sidebar(open) {
    const mobile = matchMedia('(max-width: 768px)').matches;
    const side = $('.chat-sidebar');
    const restoreFocus = !open && mobile && side.contains(document.activeElement);
    app.classList.toggle('sidebar-open', open && mobile);
    $('[data-close-sidebar].chat-backdrop').hidden = !open || !mobile;
    $('[data-open-sidebar]').setAttribute('aria-expanded', String(open && mobile));
    main.inert = open && mobile;
    if (open && mobile) {
      side.setAttribute('role', 'dialog');
      side.setAttribute('aria-modal', 'true');
      side.querySelector('[data-close-sidebar]').focus();
    } else {
      side.removeAttribute('role');
      side.removeAttribute('aria-modal');
      if (restoreFocus) $('[data-open-sidebar]').focus();
    }
  }
  function setMode(next) {
    if (busy) return;
    mode = next === 'agent' ? 'agent' : 'planning';
    const agent = mode === 'agent';
    main.classList.toggle('is-agent-preview', agent);
    app.classList.toggle('is-voice-mode', agent);
    $('[data-agent-preview]').hidden = !agent;
    $('[data-chat-scroll]').hidden = agent;
    $('.chat-composer-area').hidden = agent;
    $('[data-agent-open]').setAttribute('aria-pressed', String(agent));
    $('[data-chat-title]').textContent = agent ? t('Home agent', 'وكيل المنزل') : current?.title || t('Planning', 'التخطيط');
    setProjectUrl();
    sidebar(false);
    app.dispatchEvent(new CustomEvent('charm:agent-mode', { detail: { active: agent } }));
  }
  function renderHistory() {
    history.replaceChildren();
    $('[data-history-empty]').hidden = projects.length > 0;
    for (const project of projects) {
      const row = el('div', `chat-history-row${project.id === current?.id ? ' is-active' : ''}`);
      const open = el('button', 'chat-history-open');
      open.type = 'button';
      open.title = project.title;
      if (project.id === current?.id) open.setAttribute('aria-current', 'page');
      open.append(icon('message'), el('span', '', project.title));
      open.addEventListener('click', () => { setMode('planning'); loadProject(project); });
      const remove = el('button', 'chat-icon-btn');
      remove.type = 'button';
      remove.setAttribute('aria-label', `${t('Delete project', 'حذف المشروع')}: ${project.title}`);
      remove.append(icon('trash'));
      remove.addEventListener('click', () => {
        deleteTarget = project;
        dialog.returnValue = '';
        dialog.showModal();
      });
      row.append(open, remove);
      history.append(row);
    }
  }
  function setProjectUrl() {
    const url = new URL(location.href);
    if (current) url.searchParams.set('project', current.id);
    else url.searchParams.delete('project');
    if (mode === 'agent') url.searchParams.set('mode', 'home');
    else url.searchParams.delete('mode');
    window.history.replaceState(null, '', url);
    app.querySelectorAll('.chat-top-actions input[name="next"], .voice-appearance input[name="next"]').forEach(field => {
      const translated = new URL(field.value, location.origin);
      translated.search = '';
      if (current) translated.searchParams.set('project', current.id);
      if (mode === 'agent') translated.searchParams.set('mode', 'home');
      field.value = translated.pathname + translated.search;
    });
  }
  function thinkingPanel(content = '', live = false) {
    const details = el('details', 'chat-thinking');
    details.open = live;
    const summary = el('summary', '', live ? t('Thinking…', 'جارٍ التفكير…') : t('Thinking', 'التفكير'));
    const body = el('p', '', content);
    body.dir = 'auto';
    details.append(summary, body);
    return { details, summary, body };
  }
  function answerContent(content) {
    const body = el('div', 'chat-message-text');
    body.dir = 'auto';
    for (const paragraph of content.split(/\n[ \t]*\n+/)) {
      body.append(el('p', 'chat-answer-paragraph', paragraph));
    }
    return body;
  }
  function scrollStream() {
    const scroll = $('[data-chat-scroll]');
    if (scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 180) scroll.scrollTop = scroll.scrollHeight;
  }
  function renderConversation() {
    main.classList.toggle('has-conversation', !!current);
    $('[data-chat-welcome]').hidden = !!current;
    $('[data-chat-suggestions]').hidden = !!current;
    thread.hidden = !current;
    $('[data-chat-status]').textContent = defaultNote();
    $('[data-chat-title]').textContent = mode === 'agent' ? t('Home agent', 'وكيل المنزل') : current?.title || t('Planning', 'التخطيط');
    thread.replaceChildren();
    if (current) {
      for (const message of current.messages) {
        const assistant = message.role === 'assistant';
        const block = el('article', `chat-message${assistant ? ' chat-message--assistant' : ''}`);
        block.setAttribute('aria-label', assistant ? 'Charm' : t('Your message', 'رسالتك'));
        if (assistant) {
          const heading = el('div', 'chat-message-heading');
          heading.append(el('span', 'chat-brand-mark'), el('strong', '', 'Charm'));
          block.append(heading);
        }
        if (message.attachments.length) {
          const files = el('div', 'chat-message-files');
          files.append(...message.attachments.map(plan => fileCard(plan)));
          block.append(files);
        }
        if (assistant && message.reasoning_text) block.append(thinkingPanel(message.reasoning_text).details);
        if (message.text) {
          if (assistant) block.append(answerContent(message.text));
          else {
            const text = el('p', 'chat-message-text', message.text);
            text.dir = 'auto';
            block.append(text);
          }
        }
        if (assistant && message.token_usage) {
          block.append(el('small', 'chat-message-usage', t(
            `${number.format(message.token_usage.total)} tokens · ${number.format(message.token_usage.prompt)} input + ${number.format(message.token_usage.completion)} output${message.thinking_enabled ? ' (includes thinking)' : ''}`,
            `${number.format(message.token_usage.total)} رمز · ${number.format(message.token_usage.prompt)} إدخال + ${number.format(message.token_usage.completion)} إخراج${message.thinking_enabled ? ' (يشمل التفكير)' : ''}`
          )));
        }
        thread.append(block);
      }
      if (current.reply_status !== 'complete' && current.messages.at(-1)?.role !== 'assistant') {
        const state = el('div', 'chat-system-state');
        state.setAttribute('role', 'status');
        const text = el('p');
        const processing = current.reply_status === 'processing';
        text.append(el('strong', '', processing ? t('Charm is responding…', 'جارٍ إعداد رد Charm…') : t('Your project is saved.', 'تم حفظ مشروعك.')));
        if (current.reply_status === 'not_connected') {
          text.append(document.createTextNode(t('The DeepSeek connection is not configured yet. Your messages and original PDFs are saved; PDF analysis and quotations are not enabled.', 'لم يتم إعداد الاتصال بـ DeepSeek بعد. رسائلك وملفات PDF الأصلية محفوظة؛ تحليل الملفات وعروض الأسعار غير مفعّلة.')));
        } else if (!processing) {
          text.append(document.createTextNode(current.reply_error || t('Ask Charm to respond to your latest message.', 'اطلب من Charm الرد على رسالتك الأخيرة.')));
          const retry = el('button', 'chat-retry', current.reply_status === 'failed' ? t('Retry response', 'إعادة محاولة الرد') : t('Ask Charm', 'اسأل Charm'));
          retry.type = 'button';
          retry.dataset.requestReply = '';
          retry.addEventListener('click', () => { if (!busy) requestReply(); });
          text.append(retry);
        }
        state.append(el('span', 'chat-brand-mark'), text);
        thread.append(state);
      }
    }
    renderHistory();
    setProjectUrl();
    setBusy(busy);
    requestAnimationFrame(() => { const scroll = $('[data-chat-scroll]'); scroll.scrollTop = scroll.scrollHeight; });
  }
  async function loadProject(project) {
    if (busy) return;
    const load = ++loading;
    report();
    setBusy(true);
    try {
      const data = await api(project.url);
      if (load !== loading) return;
      current = data;
      renderBalance(data.token_balance);
      pending = [];
      input.value = '';
      renderPending();
      renderConversation();
      sidebar(false);
      if (current.reply_status === 'processing') await pollReply();
    } catch (err) {
      if (current?.reply_status === 'processing') {
        current.reply_status = 'failed';
        current.reply_error = err.message;
        renderConversation();
      } else report(err.message);
    }
    finally { setBusy(false); resizeInput(); }
  }
  function acceptReply(data) {
    current = data;
    renderBalance(data.token_balance);
    projects = [current, ...projects.filter(project => project.id !== current.id)];
    renderConversation();
  }
  async function pollReply() {
    const deadline = Date.now() + 245000;
    while (current?.reply_status === 'processing') {
      if (Date.now() > deadline) throw new Error(t('The response is taking too long. Your message is saved; reload to check its status.', 'استغرق الرد وقتاً طويلاً. رسالتك محفوظة؛ أعد التحميل للتحقق من حالته.'));
      await new Promise(resolve => setTimeout(resolve, 1500));
      acceptReply(await api(current.url));
    }
  }
  function startStream(thinking) {
    thread.querySelector('.chat-system-state')?.remove();
    const block = el('article', 'chat-message chat-message--assistant is-streaming');
    block.setAttribute('aria-label', 'Charm');
    const heading = el('div', 'chat-message-heading');
    heading.append(el('span', 'chat-brand-mark'), el('strong', '', 'Charm'));
    heading.append(el('span', 'chat-stream-label', t('Responding…', 'جارٍ الرد…')));
    block.append(heading);
    const thought = thinking ? thinkingPanel('', true) : null;
    const thoughtText = document.createTextNode('');
    if (thought) { thought.body.append(thoughtText); block.append(thought.details); }
    const answer = el('div', 'chat-message-text');
    answer.dir = 'auto';
    answer.hidden = true;
    const answerText = document.createTextNode('');
    answer.append(answerText);
    block.append(answer);
    thread.append(block);
    scrollStream();
    return { thought, thoughtText, answer, answerText };
  }
  async function streamReply() {
    const response = await fetch(current.reply_url, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrf, 'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'text/event-stream' },
      body: new URLSearchParams({ thinking: thinkingEnabled ? '1' : '0' }),
    });
    if (!response.ok) {
      let data = {};
      try { data = await response.json(); } catch (_) { /* Use the generic message. */ }
      throw new Error(data.error || t('Charm could not start the response.', 'تعذر بدء رد Charm.'));
    }
    if (!(response.headers.get('content-type') || '').includes('text/event-stream')) {
      acceptReply(await response.json());
      if (current.reply_status === 'processing') await pollReply();
      return;
    }
    if (!response.body) throw new Error(t('Live responses are unavailable in this browser.', 'الردود المباشرة غير متاحة في هذا المتصفح.'));
    const live = startStream(thinkingEnabled);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let finished = false;
    function handleFrame(frame) {
      const lines = frame.split('\n');
      const event = lines.find(line => line.startsWith('event:'))?.slice(6).trim();
      const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
      if (!event || !data) return;
      const payload = JSON.parse(data);
      if (event === 'reasoning' && live.thought) {
        live.thoughtText.appendData(payload.delta);
        scrollStream();
      } else if (event === 'text') {
        live.answer.hidden = false;
        live.answerText.appendData(payload.delta);
        if (live.thought) {
          live.thought.details.open = false;
          live.thought.summary.textContent = t('Thinking', 'التفكير');
        }
        scrollStream();
      } else if (event === 'complete' || event === 'failed') {
        finished = true;
        acceptReply(payload.detail);
      }
    }
    while (!finished) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      buffer = buffer.replace(/\r\n/g, '\n');
      let boundary;
      while ((boundary = buffer.indexOf('\n\n')) !== -1) {
        handleFrame(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 2);
        if (finished) break;
      }
    }
    if (!finished) throw new Error(t('The live response stopped early.', 'توقف الرد المباشر قبل اكتماله.'));
  }
  async function requestReply() {
    if (!current) return;
    setBusy(true);
    report();
    current.reply_status = 'processing';
    renderConversation();
    try {
      await streamReply();
    } catch (err) {
      try {
        acceptReply(await api(current.url));
        if (current.reply_status === 'processing') await pollReply();
        if (current.reply_status === 'ready') report(err.message);
      } catch (_) {
        current.reply_status = 'failed';
        current.reply_error = err.message || t('Connection lost. Your message is saved.', 'انقطع الاتصال. رسالتك محفوظة.');
        renderConversation();
      }
    } finally { setBusy(false); }
  }
  function newChat() {
    if (busy) return;
    loading++;
    current = null;
    pending = [];
    input.value = '';
    setMode('planning');
    report();
    renderPending();
    renderConversation();
    sidebar(false);
    resizeInput();
    input.focus();
  }
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (busy || (!input.value.trim() && !pending.length)) return;
    report();
    const payload = new FormData();
    payload.set('message', input.value.trim());
    pending.forEach(file => payload.append('plans', file));
    setBusy(true);
    $('[data-chat-status]').textContent = t('Saving your project…', 'جارٍ حفظ مشروعك…');
    try {
      current = await api(current?.messages_url || config.conversations_url, { method: 'POST', body: payload });
      renderBalance(current.token_balance);
      projects = [current, ...projects.filter(project => project.id !== current.id)];
      pending = [];
      input.value = '';
      renderPending();
      renderConversation();
      if (current.reply_status === 'ready') await requestReply();
    } catch (err) {
      report(err.message || t('Connection lost. Your message is still here—try again.', 'انقطع الاتصال. رسالتك ما زالت هنا، حاول مجدداً.'));
      $('[data-chat-status]').textContent = t('Not sent. Your message and attachments are still in the composer.', 'لم يتم الإرسال. رسالتك ومرفقاتك ما زالت في مربع الكتابة.');
    } finally { setBusy(false); resizeInput(); input.focus(); }
  });
  input.addEventListener('input', resizeInput);
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && matchMedia('(pointer: fine)').matches) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  app.querySelectorAll('[data-choose-plan]').forEach(button => button.addEventListener('click', () => fileInput.click()));
  fileInput.addEventListener('change', () => { addFiles(fileInput.files); fileInput.value = ''; });
  app.querySelectorAll('[data-prompt]').forEach(button => button.addEventListener('click', () => {
    input.value = button.dataset.prompt;
    resizeInput(); input.focus();
  }));
  $('[data-new-chat]').addEventListener('click', newChat);
  $('[data-agent-open]').addEventListener('click', () => setMode('agent'));
  $('[data-agent-back]').addEventListener('click', () => { setMode('planning'); input.focus(); });
  $('[data-thinking-toggle]').addEventListener('click', () => {
    if (busy) return;
    thinkingEnabled = !thinkingEnabled;
    try { localStorage.setItem('charm-thinking', thinkingEnabled ? 'on' : 'off'); } catch (_) { /* Keep the in-page preference. */ }
    renderThinkingToggle();
  });
  $('[data-open-sidebar]').addEventListener('click', () => sidebar(true));
  app.querySelectorAll('[data-close-sidebar]').forEach(button => button.addEventListener('click', () => {
    sidebar(false); $('[data-open-sidebar]').focus();
  }));
  document.addEventListener('keydown', event => {
    if (!app.classList.contains('sidebar-open') || dialog.open) return;
    if (event.key === 'Escape') { sidebar(false); $('[data-open-sidebar]').focus(); }
    if (event.key === 'Tab') {
      const nodes = [...$('.chat-sidebar').querySelectorAll('button:not(:disabled), a[href]')].filter(node => node.getClientRects().length);
      const first = nodes[0], last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });
  matchMedia('(max-width: 768px)').addEventListener('change', () => sidebar(false));
  dialog.addEventListener('close', async () => {
    if (dialog.returnValue !== 'delete' || !deleteTarget || busy) return;
    const target = deleteTarget;
    setBusy(true);
    try {
      await api(target.url, { method: 'DELETE' });
      projects = projects.filter(project => project.id !== target.id);
      if (current?.id === target.id) current = null;
      renderConversation();
    } catch (err) { report(err.message); }
    finally { setBusy(false); deleteTarget = null; }
  });
  main.addEventListener('dragenter', event => {
    if (!event.dataTransfer.types.includes('Files') || busy || mode === 'agent') return;
    event.preventDefault(); dragDepth++; $('[data-drop-overlay]').hidden = false;
  });
  main.addEventListener('dragover', event => {
    if (event.dataTransfer.types.includes('Files')) event.preventDefault();
  });
  main.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) $('[data-drop-overlay]').hidden = true;
  });
  main.addEventListener('drop', event => {
    event.preventDefault(); dragDepth = 0; $('[data-drop-overlay]').hidden = true;
    if (mode === 'agent') return;
    addFiles(event.dataTransfer.files);
  });
  renderBalance(config.token_balance);
  renderThinkingToggle();
  window.addEventListener('focus', async () => {
    try { renderBalance((await api(config.usage_url)).token_balance); } catch (_) { /* Keep the last known balance. */ }
  });
  renderHistory();
  const route = new URL(location.href);
  const selected = projects.find(project => project.id === route.searchParams.get('project'));
  if (route.searchParams.get('mode') === 'home') setMode('agent');
  if (selected) loadProject(selected);
})();
