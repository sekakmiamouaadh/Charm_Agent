(() => {
  'use strict';
  const app = document.querySelector('[data-chat-app]');
  const preview = app?.querySelector('[data-voice-preview]');
  if (!preview) return;
  const config = JSON.parse(document.getElementById('charm-config').textContent).voice || {};
  const csrf = app.querySelector('[name=csrfmiddlewaretoken]').value;
  const ar = document.documentElement.lang.startsWith('ar');
  const t = (en, arabic) => ar ? arabic : en;
  const $ = selector => preview.querySelector(selector);
  const title = $('[data-voice-title]');
  const detail = $('[data-voice-detail]');
  const session = $('[data-voice-session]');
  const error = $('[data-voice-error]');
  const demoButton = $('[data-voice-demo]');
  const micButton = $('[data-voice-mic]');
  const stopButton = $('[data-voice-stop]');
  const muteButton = $('[data-voice-mute]');
  const audioButton = $('[data-voice-enable-audio]');
  let playback = $('[data-voice-audio]');
  const conversationToggle = $('[data-voice-conversation-toggle]');
  const conversation = $('[data-voice-conversation]');
  const conversationClose = $('[data-voice-conversation-close]');
  const conversationScroll = $('[data-voice-conversation-scroll]');
  const conversationEmpty = $('[data-voice-conversation-empty]');
  const conversationMessages = $('[data-voice-conversation-messages]');
  const allowanceCard = $('[data-voice-allowance]');
  const allowanceValue = $('[data-voice-allowance-value]');
  const allowanceDetail = $('[data-voice-allowance-detail]');
  let allowance = null;
  let allowanceAt = 0;
  let allowanceRevision = 0;
  let allowanceTimer = 0;
  let allowanceRequest = null;
  let allowanceFetchAt = 0;

  function renderAllowance() {
    if (!allowanceValue || !allowance) return;
    const unlimited = allowance.unlimited === true;
    const delay = Number.isFinite(allowance.countdown_delay_seconds) ? Math.max(0, allowance.countdown_delay_seconds) : 0;
    const counting = allowance.countdown_active ?? allowance.active;
    const elapsed = counting ? Math.max(0, (performance.now() - allowanceAt) / 1000 - delay) : 0;
    const seconds = Math.max(0, Math.ceil(Number(allowance.remaining_seconds) - elapsed));
    const value = unlimited ? t('Unlimited', 'غير محدود')
      : `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
    if (allowanceValue.textContent !== value) allowanceValue.textContent = value;
    const direction = unlimited ? 'auto' : 'ltr';
    if (allowanceValue.dir !== direction) allowanceValue.dir = direction;
    const caption = unlimited ? t('Admin access', 'صلاحيات المسؤول') : t('Left today', 'متبقٍ اليوم');
    if (allowanceDetail.textContent !== caption) allowanceDetail.textContent = caption;
    const description = unlimited ? t('No daily voice limit for your admin account.', 'لا يوجد حد يومي للصوت لحساب المسؤول.')
      : t('15 minutes per day. Resets at midnight, UAE time.', '١٥ دقيقة يومياً. يتجدد الرصيد عند منتصف الليل بتوقيت الإمارات.');
    if (allowanceCard.title !== description) allowanceCard.title = description;
  }
  function applyAllowance(value) {
    if (!value || typeof value.unlimited !== 'boolean'
        || (value.active !== undefined && typeof value.active !== 'boolean')
        || (value.countdown_active !== undefined && typeof value.countdown_active !== 'boolean')
        || (!value.unlimited && (!Number.isFinite(value.daily_limit_seconds) || value.daily_limit_seconds < 0
          || value.daily_limit_seconds > 86400 || !Number.isFinite(value.remaining_seconds)
          || value.remaining_seconds < 0 || value.remaining_seconds > value.daily_limit_seconds))) return;
    allowance = value;
    allowanceAt = performance.now();
    allowanceRevision++;
    renderAllowance();
  }
  async function refreshAllowance() {
    if (!active || !config.usage_url || allowanceRequest) return;
    const controller = new AbortController();
    allowanceRequest = controller;
    const revision = allowanceRevision;
    const timeout = setTimeout(() => controller.abort(), 5000);
    allowanceFetchAt = performance.now();
    try {
      const response = await fetch(config.usage_url, { credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
      if (!response.ok) return;
      const result = await response.json();
      if (active && allowanceRevision === revision) applyAllowance(result.allowance);
    } catch (_) {
      // Preserve the last known allowance during a network interruption.
    } finally {
      clearTimeout(timeout);
      if (allowanceRequest === controller) allowanceRequest = null;
    }
  }
  function stopAllowanceUpdates() {
    clearTimeout(allowanceTimer);
    allowanceTimer = 0;
    allowanceRequest?.abort();
    allowanceRequest = null;
  }
  function updateAllowance() {
    clearTimeout(allowanceTimer);
    allowanceTimer = 0;
    if (!active || !allowanceCard) return;
    renderAllowance();
    const refreshAfter = liveReady || allowance?.active ? 10000 : 60000;
    if (!allowanceFetchAt || performance.now() - allowanceFetchAt >= refreshAfter
        || (allowance?.reset_at && Date.parse(allowance.reset_at) <= Date.now())) refreshAllowance();
    // A separate, bounded UI timer keeps accounting out of the canvas loop.
    allowanceTimer = setTimeout(updateAllowance, 1000);
  }
  const captions = new window.CharmVoiceTranscript({
    messages: conversationMessages, scroll: conversationScroll, empty: conversationEmpty,
    visible: () => active && !conversation.hidden, ar,
    reducedMotion: matchMedia('(prefers-reduced-motion: reduce)'),
  });
  const addTranscript = update => captions.add(update);
  const clearTranscript = () => captions.clear();
  function closeConversation(restoreFocus = false) {
    if (conversation.hidden) return;
    conversation.hidden = true;
    preview.classList.remove('has-conversation');
    conversationToggle.setAttribute('aria-expanded', 'false');
    captions.pause();
    if (restoreFocus) conversationToggle.focus();
  }
  conversationToggle.addEventListener('click', () => {
    if (!conversation.hidden) { closeConversation(true); return; }
    closeMenu();
    conversation.hidden = false;
    preview.classList.add('has-conversation');
    conversationToggle.setAttribute('aria-expanded', 'true');
    captions.open();
    conversationClose.focus();
  });
  conversationClose.addEventListener('click', () => closeConversation(true));
  const menuToggle = $('[data-voice-menu-toggle]');
  const menu = $('[data-voice-menu]');
  const themeButton = $('[data-voice-theme]');
  const siteThemeButton = app.querySelector('.chat-topbar [data-theme-toggle]');
  const focusButton = $('[data-voice-focus]');
  const stateButtons = [...preview.querySelectorAll('[data-voice-state]')];
  const sceneButtons = [...preview.querySelectorAll('[data-voice-scene]')];
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const bars = Array.from({ length: 9 }, () => {
    const bar = document.createElement('span');
    $('[data-voice-wave]').append(bar);
    return bar;
  });
  const states = {
    idle: [t('Ready', 'جاهز'), t('Speak with Charm · Voice powered by OpenAI', 'تحدّث مع Charm · الصوت عبر OpenAI'), t('Ready to connect', 'جاهز للاتصال')],
    connecting: [t('Connecting', 'جارٍ الاتصال'), t('Opening your voice conversation…', 'جارٍ بدء المحادثة الصوتية…'), t('Connecting to GPT-Live', 'جارٍ الاتصال بـ GPT-Live')],
    ending: [t('Ending', 'جارٍ الإنهاء'), t('Finishing your voice session…', 'جارٍ إنهاء المحادثة الصوتية…'), t('Ending conversation', 'جارٍ إنهاء المحادثة')],
    listening: [t('Listening', 'أستمع'), t('Listening animation preview', 'معاينة حركة الاستماع'), t('Listening · Motion demo', 'استماع · عرض تجريبي')],
    thinking: [t('Thinking', 'أفكّر'), t('Thinking animation preview', 'معاينة حركة التفكير'), t('Thinking · Motion demo', 'تفكير · عرض تجريبي')],
    speaking: [t('Speaking', 'أتحدّث'), t('Reply animation preview', 'معاينة حركة الرد'), t('Speaking · Motion demo', 'ردّ · عرض تجريبي')],
  };
  const scenes = {
    evening: { name: t('Evening atmosphere', 'أجواء المساء'), description: t('Softer light. A quieter evening.', 'إضاءة خافتة. أجواء هادئة.'), light: t('25%', '٢٥٪'), shades: t('Closed', 'مغلقة') },
    focus: { name: t('Room to focus', 'مساحة للتركيز'), description: t('Brighter light. A clearer head.', 'إضاءة أوضح، وأفكار أكثر صفاءً.'), light: t('85%', '٨٥٪'), shades: t('Open', 'مفتوحة') },
    away: { name: t('Until you’re home', 'حتى تعود إلى المنزل'), description: t('Lights down. Everything at rest.', 'إضاءة مطفأة. كل شيء في هدوء.'), light: t('Off', 'مطفأة'), shades: t('Closed', 'مغلقة') },
  };
  let mode = 'idle';
  let muted = false;
  let state = 'idle';
  let scene = 'evening';
  let autoplay = false;
  let timer = 0;
  let animation = 0;
  let stream = null;
  let audioContext = null;
  let analyser = null;
  let samples = null;
  let frequencies = null;
  let outputAnalyser = null;
  let outputSamples = null;
  let outputFrequencies = null;
  let outputSource = null;
  let inputSource = null;
  const meterHeights = new Uint8Array(9);
  let lastAudioFrame = 0;
  let inputLevel = 0;
  let outputLevel = 0;
  let lastOutputAt = 0;
  let lastActivityAt = 0;
  let live = null;
  let liveReady = false;
  let backendThinking = false;
  let ending = false;
  let requestId = 0;
  let micLevel = 0;
  let energy = 0.15;
  let active = !preview.hidden && !document.hidden;
  let lightTheme = document.documentElement.dataset.theme === 'light';

  function closeMenu(restoreFocus = false) {
    if (menu.hidden) return;
    menu.hidden = true;
    menuToggle.setAttribute('aria-expanded', 'false');
    if (restoreFocus) menuToggle.focus();
  }

  menuToggle.addEventListener('click', () => {
    if (!menu.hidden) { closeMenu(true); return; }
    menu.hidden = false;
    menuToggle.setAttribute('aria-expanded', 'true');
    menu.querySelector('button, a[href]')?.focus();
  });
  document.addEventListener('pointerdown', event => {
    if (!menu.hidden && !menu.contains(event.target) && !menuToggle.contains(event.target)) closeMenu();
  });
  document.addEventListener('focusin', event => {
    if (!menu.hidden && !menu.contains(event.target) && !menuToggle.contains(event.target)) closeMenu();
  });
  function syncTheme() {
    if (!themeButton) return;
    const light = document.documentElement.dataset.theme === 'light';
    themeButton.setAttribute('aria-pressed', String(light));
    themeButton.setAttribute('aria-label', themeButton.getAttribute(light ? 'data-label-dark' : 'data-label-light'));
  }
  themeButton?.addEventListener('click', () => {
    // Reuse the site's persistence and browser-chrome update without changing shared UI.
    siteThemeButton?.click();
    syncTheme();
    closeMenu(true);
  });

  function show(next) {
    state = next;
    preview.dataset.state = state;
    preview.dataset.source = mode;
    preview.dataset.muted = String(muted);
    const [heading, description, status] = states[state];
    title.textContent = muted && state === 'listening' ? t('Muted', 'مكتوم') : heading;
    const liveDetails = {
      listening: muted ? t('Unmute when you’re ready.', 'أعِد تشغيل الصوت عندما تكون جاهزاً.') : t('I’m here. Go ahead.', 'أنا معك. تفضّل.'),
      thinking: t('Working on it.', 'أعمل على ذلك.'),
      speaking: t('You can interrupt me.', 'يمكنك مقاطعتي.'),
    };
    detail.textContent = mode === 'mic' ? (liveDetails[state] || description) : description;
    session.textContent = mode === 'mic' && liveReady ? t('Live voice · GPT-Live', 'محادثة مباشرة · GPT-Live') : status;
    stopButton.hidden = mode === 'idle';
    stopButton.disabled = ending;
    micButton.hidden = mode === 'mic';
    muteButton.hidden = mode !== 'mic' || !liveReady || ending;
    demoButton.disabled = mode === 'mic';
    stateButtons.forEach(button => { button.disabled = mode === 'mic'; });
    muteButton.setAttribute('aria-pressed', String(muted));
    muteButton.setAttribute('aria-label', muted ? t('Unmute microphone', 'إلغاء كتم الميكروفون') : t('Mute microphone', 'كتم الميكروفون'));
    muteButton.lastElementChild.textContent = muted ? t('Unmute', 'إلغاء الكتم') : t('Mute', 'كتم الصوت');
    demoButton.setAttribute('aria-pressed', String(autoplay));
    $('[data-voice-demo-label]').textContent = autoplay ? t('Stop demo', 'إيقاف العرض') : t('Play demo', 'عرض الحركة');
    stateButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.voiceState === state)));
    requestRender();
  }

  function stop() {
    requestId++;
    clearTimeout(timer);
    clearTimeout(drawingRecoveryTimer);
    drawingRecoveryTimer = 0;
    autoplay = false;
    const oldLive = live;
    live = null;
    liveReady = false;
    ending = false;
    backendThinking = false;
    const oldStream = stream;
    stream = null;
    oldLive?.dispose();
    oldStream?.getTracks().forEach(track => track.stop());
    inputSource?.disconnect();
    inputSource = null;
    analyser?.disconnect();
    analyser = null;
    samples = null;
    frequencies = null;
    outputSource?.disconnect();
    outputSource = null;
    outputAnalyser?.disconnect();
    outputAnalyser = null;
    outputSamples = null;
    outputFrequencies = null;
    playback.pause();
    playback.srcObject = null;
    playback.removeAttribute('src');
    playback.load();
    audioButton.hidden = true;
    error.hidden = true;
    inputLevel = outputLevel = 0;
    lastOutputAt = lastActivityAt = 0;
    if (audioContext && audioContext.state !== 'closed') audioContext.close().catch(() => {});
    audioContext = null;
    micLevel = 0;
    neuralPulses.length = 0;
    lastMicLevel = 0;
    emissionElapsed = 1;
    bars.forEach(bar => { bar.style.transform = 'scaleY(.125)'; });
    meterHeights.fill(2);
    lastAudioFrame = 0;
    mode = 'idle';
    muted = false;
    micButton.disabled = false;
    muteButton.disabled = false;
    micButton.lastElementChild.textContent = t('Start', 'ابدأ');
    show('idle');
  }

  function cycle(index) {
    if (!autoplay || !active) return;
    show(['listening', 'thinking', 'speaking'][index]);
    timer = window.setTimeout(() => cycle((index + 1) % 3), [2500, 2200, 3200][index]);
  }
  demoButton.addEventListener('click', () => {
    closeMenu(true);
    const wasPlaying = autoplay;
    stop();
    if (wasPlaying) return;
    mode = 'demo';
    autoplay = true;
    cycle(0);
  });
  stateButtons.forEach(button => button.addEventListener('click', () => {
    closeMenu(true);
    stop();
    mode = 'demo';
    show(button.dataset.voiceState);
  }));
  sceneButtons.forEach(button => button.addEventListener('click', () => {
    scene = button.dataset.voiceScene;
    preview.dataset.scene = scene;
    const content = scenes[scene];
    $('[data-voice-scene-title]').textContent = content.name;
    $('[data-voice-scene-description]').textContent = content.description;
    $('[data-voice-scene-light]').textContent = content.light;
    $('[data-voice-scene-shades]').textContent = content.shades;
    sceneButtons.forEach(item => item.setAttribute('aria-pressed', String(item === button)));
    requestRender();
  }));
  focusButton.addEventListener('click', () => {
    closeMenu(true);
    const focused = preview.classList.toggle('is-focused');
    focusButton.setAttribute('aria-pressed', String(focused));
    focusButton.lastElementChild.textContent = focused ? t('Show scenes', 'عرض المشاهد') : t('Hide scenes', 'إخفاء المشاهد');
  });

  const errors = {
    not_configured: t('Live voice needs an OpenAI API key on the server. You can still use Play demo.', 'تحتاج المحادثة المباشرة إلى مفتاح OpenAI على الخادم. يمكنك استخدام عرض الحركة.'),
    credentials: t('OpenAI rejected the server key. Check the key and GPT-Live access.', 'رفض OpenAI مفتاح الخادم. تحقّق من المفتاح وصلاحية GPT-Live.'),
    provider_limit: t('OpenAI’s API usage limit was reached. Check API billing and limits.', 'تم بلوغ حد استخدام OpenAI API. تحقّق من الرصيد والحدود.'),
    credits: t('OpenAI API credit is needed before voice can connect.', 'تحتاج المحادثة الصوتية إلى رصيد في حساب OpenAI API.'),
    rate_limit: t('The voice session limit has been reached. Please try again later.', 'وصلت إلى حد المحادثات الصوتية. حاول لاحقاً.'),
    quota: t('Your daily voice allowance is used up. It resets at midnight, UAE time.', 'انتهى رصيد الصوت اليومي. يتجدد عند منتصف الليل بتوقيت الإمارات.'),
    active_session: t('A voice call is already active on your account. End it before starting another.', 'توجد مكالمة صوتية نشطة في حسابك. أنهِها قبل بدء مكالمة أخرى.'),
    monitor_unavailable: t('Voice is temporarily unavailable. Please try again shortly.', 'المحادثة الصوتية غير متاحة مؤقتاً. حاول مجدداً بعد قليل.'),
    connection_timeout: t('Voice took too long to connect. Check your connection and try again.', 'استغرق الاتصال الصوتي وقتاً طويلاً. تحقّق من الشبكة وحاول مجدداً.'),
    connection_lost: t('The voice connection was interrupted. Start again to reconnect.', 'انقطع الاتصال الصوتي. ابدأ من جديد لإعادة الاتصال.'),
    mute_failed: t('Couldn’t confirm the microphone change, so the session was closed. Please reconnect.', 'تعذّر تأكيد تغيير الميكروفون، لذا أُغلقت المحادثة. أعد الاتصال.'),
  };
  function showError(code) {
    error.textContent = errors[code] || t('Couldn’t connect to GPT-Live. Please try again.', 'تعذّر الاتصال بـ GPT-Live. حاول مجدداً.');
    error.hidden = false;
  }
  async function enableAudio() {
    try {
      if (audioContext?.state === 'suspended') await audioContext.resume();
      await live?.resumePlayback();
      if (mode !== 'mic' || ending) { playback.pause(); return; }
      audioButton.hidden = true;
    } catch (_) {
      if (mode === 'mic' && !ending) audioButton.hidden = false;
    }
  }
  audioButton.addEventListener('click', enableAudio);
  function finishSession() {
    if (mode !== 'mic' || !live) { stop(); micButton.focus(); return; }
    live.end();
  }
  micButton.addEventListener('click', async () => {
    stop();
    const attempt = requestId;
    if (!config.configured) { showError('not_configured'); return; }
    if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection || !window.CharmLiveSession) {
      error.textContent = t('Use a browser with microphone support over HTTPS or localhost.', 'استخدم متصفحاً يدعم الميكروفون عبر HTTPS أو localhost.');
      error.hidden = false;
      return;
    }
    clearTranscript();
    drawingRecoveryAttempts = 0;
    recoverDrawing();
    mode = 'mic';
    show('connecting');
    detail.textContent = t('Allow microphone access to continue.', 'اسمح باستخدام الميكروفون للمتابعة.');
    try {
      // Resume during the user's click so browsers can authorize audio playback.
      const AudioContextClass = window.AudioContext || window.webkitAudioContext;
      if (!AudioContextClass) throw new Error('UnsupportedAudio');
      const openedContext = new AudioContextClass();
      audioContext = openedContext;
      // MediaElementSource belongs to its AudioContext for life; use a fresh
      // element for a new call after the previous context has been closed.
      const nextPlayback = playback.cloneNode(false);
      playback.replaceWith(nextPlayback);
      playback = nextPlayback;
      if (openedContext.state === 'suspended') await openedContext.resume();
      if (attempt !== requestId || !active) return;
      const granted = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }, video: false });
      if (attempt !== requestId || !active) { granted.getTracks().forEach(track => track.stop()); return; }
      stream = granted;
      analyser = openedContext.createAnalyser();
      analyser.fftSize = 512;
      analyser.smoothingTimeConstant = 0.8;
      samples = new Uint8Array(analyser.fftSize);
      frequencies = new Uint8Array(analyser.frequencyBinCount);
      inputSource = openedContext.createMediaStreamSource(stream);
      inputSource.connect(analyser);
      stream.getAudioTracks()[0].addEventListener('ended', () => { if (stream === granted) stop(); }, { once: true });
      show('connecting');
      const current = new window.CharmLiveSession({
        url: config.session_url, csrf, ar, playback, outputMode: config.output_mode,
        maxDuration: config.max_duration_seconds === null ? null : Number(config.max_duration_seconds),
        onAllowance(value) { if (live === current) applyAllowance(value); },
        onReady() {
          if (live !== current) return;
          liveReady = true;
          refreshAllowance();
          lastActivityAt = performance.now();
          show('listening');
          muteButton.focus();
        },
        onOutput(element) {
          if (element instanceof MediaStream) {
            if (live !== current) { element.getTracks().forEach(track => track.stop()); return; }
            outputSource?.disconnect();
            outputAnalyser?.disconnect();
            outputAnalyser = openedContext.createAnalyser();
            outputAnalyser.fftSize = 512;
            outputAnalyser.smoothingTimeConstant = .75;
            outputSamples = new Uint8Array(outputAnalyser.fftSize);
            outputFrequencies = new Uint8Array(outputAnalyser.frequencyBinCount);
            outputSource = openedContext.createMediaStreamSource(element);
            outputSource.connect(outputAnalyser);
            playback.srcObject = element;
            enableAudio();
            return;
          }
          if (live !== current || element !== playback || outputSource) return;
          outputAnalyser = openedContext.createAnalyser();
          outputAnalyser.fftSize = 512;
          outputAnalyser.smoothingTimeConstant = .75;
          outputSamples = new Uint8Array(outputAnalyser.fftSize);
          outputFrequencies = new Uint8Array(outputAnalyser.frequencyBinCount);
          outputSource = openedContext.createMediaElementSource(element);
          outputSource.connect(outputAnalyser);
          outputAnalyser.connect(openedContext.destination);
        },
        onAudioBlocked(blocked) { if (live === current) audioButton.hidden = !blocked; },
        onPlaybackError() {
          if (live !== current) return;
          error.textContent = t('Audio could not be played. The complete answer is in the conversation.',
            'تعذّر تشغيل الصوت. الإجابة الكاملة موجودة في المحادثة.');
          error.hidden = false;
        },
        onThinking(value) { if (live === current) backendThinking = value; },
        onTranscript(update) { if (live === current) addTranscript(update); },
        onEnding() {
          if (live !== current) return;
          ending = true;
          playback.pause();
          audioButton.hidden = true;
          show('ending');
        },
        onClosed(result) {
          if (live !== current) return;
          // Detach before stopping tracks: ended listeners must not dispose twice.
          live = null;
          stop();
          allowanceFetchAt = 0;
          refreshAllowance();
          if (result.error) showError(result.error);
          else if (!result.confirmed) {
            error.textContent = t('Connection closed. Final usage couldn’t be confirmed.', 'أُغلق الاتصال. تعذّر تأكيد الاستهلاك النهائي.');
            error.hidden = false;
          } else if (result.reason === 'duration_limit' || result.reason === 'idle') {
            detail.textContent = result.reason === 'idle'
              ? t('Paused after inactivity. Start again whenever you’re ready.', 'توقّفت المحادثة لعدم النشاط. ابدأ مجدداً عندما تكون جاهزاً.')
              : t('Your daily voice allowance has ended. It resets at midnight, UAE time.', 'انتهى رصيد الصوت اليومي. يتجدد عند منتصف الليل بتوقيت الإمارات.');
          }
          if (active) micButton.focus();
        },
      });
      live = current;
      await current.start(stream);
    } catch (failure) {
      if (attempt !== requestId) return;
      stop();
      error.textContent = failure.name === 'NotAllowedError'
        ? t('Allow microphone access in your browser, then try again.', 'اسمح باستخدام الميكروفون في المتصفح، ثم حاول مجدداً.')
        : t('The microphone isn’t available. Check your input device and try again.', 'الميكروفون غير متاح. تحقّق من جهاز الإدخال وحاول مجدداً.');
      error.hidden = false;
    }
  });
  muteButton.addEventListener('click', async () => {
    if (mode !== 'mic' || !liveReady || !live || ending || muteButton.disabled) return;
    const current = live;
    const next = !muted;
    muteButton.disabled = true;
    // Muting is immediate locally; unmuting waits for the acknowledged server command.
    if (next) { muted = true; show(state); }
    try {
      await current.setMuted(next);
      if (current !== live) return;
      muted = next;
      inputLevel = 0;
      show(state);
    } catch (_) {
      if (current !== live) return;
      stop();
      showError('mute_failed');
    } finally {
      if (current === live) muteButton.disabled = false;
    }
  });
  stopButton.addEventListener('click', finishSession);
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !active) return;
    if (!menu.hidden) { event.preventDefault(); closeMenu(true); return; }
    if (!conversation.hidden) { event.preventDefault(); closeConversation(true); return; }
    if (mode !== 'idle' && !ending) finishSession();
  });

  // Sample the actual SVG: every particle keeps the logo's own rose-gold gradient.
  let canvas = $('[data-voice-canvas]');
  let particlePainter = window.CharmParticlePainter?.create(canvas) || null;
  // A canvas that already acquired WebGL cannot acquire a 2D context. A fresh
  // element preserves the accessible fallback if the GPU path is unavailable.
  if (!particlePainter && window.CharmParticlePainter) {
    const replacement = canvas.cloneNode(false);
    canvas.replaceWith(replacement);
    canvas = replacement;
  }
  let drawing = particlePainter ? null : canvas.getContext('2d', { alpha: true, desynchronized: true });
  const core = canvas.parentElement;
  const touchSurface = $('[data-voice-touch]');
  const emblemImage = $('[data-voice-emblem]');
  let emblemReady = false;
  let size = 0;
  let lastFrame = 0;
  let nextFrameAt = 0;
  let pixelRatio = 1;
  let contextLost = false;
  let drawingFailed = false;
  let drawingRecoveryTimer = 0;
  let drawingRecoveryAttempts = 0;
  let staticPaintDirty = true;
  const FRAME_INTERVAL = 1000 / 60;
  const FRAME_RATES = [60, 30];
  let frameRateIndex = 0;
  let frameCost = 0, measuredFrames = 0, lastRateChange = 0;

  let flowPhase = 0;
  let response = 0;
  let emblemWidth = 313;
  let emblemHeight = 368;
  let particles = [];
  let colorGroups = [];
  let neuralCells = [];
  let neuralPaths = [];
  const neuralPulses = [];
  let emissionElapsed = 1;
  let emissionIndex = 0;
  let lastMicLevel = 0;
  const pointer = { x: 0, y: 0, strength: 0, active: false, id: null };
  const ripple = { x: 0, y: 0, age: 10 };

  async function loadEmblem() {
    if (!drawing && !particlePainter) { core.classList.add('has-fallback'); return; }
    try {
      await emblemImage.decode();
      emblemWidth = emblemImage.naturalWidth;
      emblemHeight = emblemImage.naturalHeight;
      const sampler = document.createElement('canvas');
      sampler.width = emblemWidth;
      sampler.height = emblemHeight;
      const context = sampler.getContext('2d', { willReadFrequently: true });
      context.drawImage(emblemImage, 0, 0);
      const { data } = context.getImageData(0, 0, emblemWidth, emblemHeight);
      const { labels, cells } = identifyCells(data);
      const groups = new Map();
      // A lightly jittered grid keeps the cloud dense without a visible dot-matrix pattern.
      const spacing = 2.1;
      for (let row = 0, y = 1; y < emblemHeight; row++, y += spacing) {
        for (let x = 1 + (row % 2) * spacing / 2; x < emblemWidth; x += spacing) {
          const sampleX = x + Math.sin(x * 19.13 + y * 7.31) * .62;
          const sampleY = y + Math.sin(x * 8.17 + y * 23.71) * .62;
          if (sampleX < 0 || sampleX >= emblemWidth || sampleY < 0 || sampleY >= emblemHeight) continue;
          const pixel = (Math.floor(sampleY) * emblemWidth + Math.floor(sampleX)) * 4;
          if (data[pixel + 3] < 190) continue;
          const red = data[pixel], green = data[pixel + 1], blue = data[pixel + 2];
          const key = `${red >> 3}:${green >> 3}:${blue >> 3}`;
          if (!groups.has(key)) groups.set(key, { points: [], red: 0, green: 0, blue: 0 });
          const group = groups.get(key);
          const cell = cells[labels[pixel / 4] - 1];
          const point = { red, green, blue, homeX: sampleX, homeY: sampleY, x: sampleX, y: sampleY, vx: 0, vy: 0,
            // Every part moves. Thin profile and base strokes use quieter idle waves.
            flowWeight: cell?.neural ? 1 : .65,
            phase: x * .036 + y * .028, radius: .98 + ((row + Math.floor(x)) % 4) * .1,
            waveXSin: Math.sin(sampleX * .036), waveXCos: Math.cos(sampleX * .036),
            waveYSin: Math.sin(sampleY * .043), waveYCos: Math.cos(sampleY * .043) };
          point.phaseSin = Math.sin(point.phase); point.phaseCos = Math.cos(point.phase);
          if (cell?.neural) { point.cell = cell; cell.points.push(point); }
          particles.push(point);
          group.points.push(point);
          group.red += red; group.green += green; group.blue += blue;
        }
      }
      colorGroups = [...groups.values()].map(group => ({ points: group.points,
        color: `rgb(${Math.round(group.red / group.points.length)},${Math.round(group.green / group.points.length)},${Math.round(group.blue / group.points.length)})` }));
      neuralCells = cells.filter(cell => cell.neural && cell.points.length > 5);
      buildNeuralPaths();
      emblemReady = true;
      staticPaintDirty = true;
      core.classList.add('has-emblem');
      requestRender();
    } catch (_) {
      core.classList.add('has-fallback');
    }
  }

  // Label the logo's real, separate cells once. No invented lines cross the mark.
  function identifyCells(data) {
    const length = emblemWidth * emblemHeight;
    const labels = new Uint16Array(length);
    const queue = new Int32Array(length);
    const cells = [];
    for (let start = 0; start < length; start++) {
      if (labels[start] || data[start * 4 + 3] < 140) continue;
      const id = cells.length + 1;
      let read = 0, write = 1, sumX = 0, sumY = 0, maxX = 0, maxY = 0;
      queue[0] = start;
      labels[start] = id;
      const visit = index => {
        if (labels[index] || data[index * 4 + 3] < 140) return;
        labels[index] = id;
        queue[write++] = index;
      };
      while (read < write) {
        const pixel = queue[read++];
        const x = pixel % emblemWidth, y = Math.floor(pixel / emblemWidth);
        sumX += x; sumY += y;
        maxX = Math.max(maxX, x); maxY = Math.max(maxY, y);
        if (x > 0) visit(pixel - 1);
        if (x + 1 < emblemWidth) visit(pixel + 1);
        if (y > 0) visit(pixel - emblemWidth);
        if (y + 1 < emblemHeight) visit(pixel + emblemWidth);
      }
      cells.push({ x: sumX / write, y: sumY / write, points: [], light: 0,
        neural: write > 10 && maxX < emblemWidth * .93 && maxY < emblemHeight * .79 });
    }
    return { labels, cells };
  }

  function buildNeuralPaths() {
    const count = neuralCells.length;
    if (!count) return;
    const edges = Array.from({ length: count }, () => []);
    const distance = (a, b) => Math.hypot(neuralCells[a].x - neuralCells[b].x, neuralCells[a].y - neuralCells[b].y);
    // A minimum spanning tree reaches every cell, including the smaller outer ones.
    const joined = new Set([0]);
    while (joined.size < count) {
      let from = 0, to = -1, best = Infinity;
      for (const a of joined) for (let b = 0; b < count; b++) {
        if (joined.has(b)) continue;
        const weight = distance(a, b);
        if (weight < best) { from = a; to = b; best = weight; }
      }
      edges[from].push([to, best]); edges[to].push([from, best]);
      joined.add(to);
    }
    // Nearby folds offer short alternate routes; the network itself stays invisible.
    for (let a = 0; a < count; a++) for (let b = a + 1; b < count; b++) {
      const weight = distance(a, b);
      if (weight < 58 && !edges[a].some(([index]) => index === b)) {
        edges[a].push([b, weight]); edges[b].push([a, weight]);
      }
    }
    neuralPaths = [[.3, .58], [.43, .26], [.65, .49]].map(([x, y]) => {
      let origin = 0, nearest = Infinity;
      neuralCells.forEach((cell, index) => {
        const d = Math.hypot(cell.x - x * emblemWidth, cell.y - y * emblemHeight);
        if (d < nearest) { nearest = d; origin = index; }
      });
      const times = new Float32Array(count).fill(Infinity);
      const visited = new Set();
      times[origin] = 0;
      for (let step = 0; step < count; step++) {
        let next = -1;
        for (let index = 0; index < count; index++) {
          if (!visited.has(index) && (next < 0 || times[index] < times[next])) next = index;
        }
        visited.add(next);
        for (const [index, weight] of edges[next]) times[index] = Math.min(times[index], times[next] + weight * .0028);
      }
      return times;
    });
  }

  function updateNeuralLights(dt) {
    emissionElapsed += dt;
    for (let index = neuralPulses.length - 1; index >= 0; index--) {
      neuralPulses[index].age += dt;
      if (neuralPulses[index].age > 2.4) neuralPulses.splice(index, 1);
    }
    let strength = 0;
    if (mode === 'mic') {
      // Both local speech and actual assistant playback light the same neural cells.
      if (micLevel > .075 && emissionElapsed > .23 && (micLevel - lastMicLevel > .018 || emissionElapsed > .38)) {
        strength = Math.min(1, .3 + micLevel * 1.3);
      } else if (backendThinking && emissionElapsed > .8 && !ending) strength = .36;
    } else if (mode === 'demo') {
      const interval = { listening: .72, thinking: .62, speaking: .38 }[state];
      if (emissionElapsed >= interval) strength = { listening: .55, thinking: .43, speaking: .78 }[state];
    }
    lastMicLevel = micLevel;
    if (strength && neuralPaths.length) {
      neuralPulses.push({ age: 0, strength, path: neuralPaths[emissionIndex++ % neuralPaths.length] });
      if (neuralPulses.length > 6) neuralPulses.shift();
      emissionElapsed = 0;
    }
    neuralCells.forEach((cell, index) => {
      let light = 0;
      for (const pulse of neuralPulses) {
        const offset = (pulse.age - pulse.path[index] - .13) / .16;
        light += pulse.strength * Math.exp(-offset * offset * 2);
      }
      cell.light = Math.min(1, light);
    });
  }

  function updatePointer(event) {
    if (!active || reducedMotion.matches || !event.isPrimary) return;
    const bounds = core.getBoundingClientRect();
    const scale = size * .72 / emblemHeight;
    if (!scale) return;
    pointer.x = (event.clientX - bounds.left - (size - emblemWidth * scale) / 2) / scale;
    pointer.y = (event.clientY - bounds.top - (size - emblemHeight * scale) / 2) / scale;
    pointer.active = true;
    core.classList.add('is-interacting');
    requestRender();
  }
  function clearPointer() {
    const id = pointer.id;
    pointer.id = null;
    pointer.active = false;
    core.classList.remove('is-interacting');
    if (id !== null && touchSurface.hasPointerCapture(id)) touchSurface.releasePointerCapture(id);
  }
  touchSurface.addEventListener('pointerenter', event => {
    if (event.pointerType === 'mouse') updatePointer(event);
  });
  touchSurface.addEventListener('pointermove', event => {
    if (event.pointerType === 'mouse' || event.pointerId === pointer.id) updatePointer(event);
  });
  touchSurface.addEventListener('pointerdown', event => {
    if (!active || reducedMotion.matches || !event.isPrimary) return;
    pointer.id = event.pointerId;
    touchSurface.setPointerCapture(event.pointerId);
    updatePointer(event);
    ripple.x = pointer.x; ripple.y = pointer.y; ripple.age = 0;
  });
  touchSurface.addEventListener('pointerleave', event => {
    if (event.pointerType === 'mouse' && pointer.id === null) clearPointer();
  });
  touchSurface.addEventListener('pointerup', event => {
    if (event.pointerId === pointer.id) clearPointer();
  });
  touchSurface.addEventListener('pointercancel', event => {
    if (event.pointerId === pointer.id) clearPointer();
  });
  touchSurface.addEventListener('lostpointercapture', event => {
    if (event.pointerId === pointer.id) clearPointer();
  });
  window.addEventListener('blur', clearPointer);

  function resize(force = false) {
    const width = core.clientWidth;
    if (!width || (!drawing && !particlePainter)) return;
    const ratio = Math.min(window.devicePixelRatio || 1, particlePainter ? 2 : 1.5);
    const pixels = Math.round(width * ratio);
    const changed = size !== width || pixelRatio !== ratio || canvas.width !== pixels || canvas.height !== pixels;
    if (!changed && !force) return;
    size = width;
    pixelRatio = ratio;
    if (canvas.width !== pixels || force) canvas.width = pixels;
    if (canvas.height !== pixels || force) canvas.height = pixels;
    if (!contextLost && drawing) drawing.setTransform(ratio, 0, 0, ratio, 0, 0);
    staticPaintDirty = true;
    clearPointer();
    requestRender();
  }
  function recoverDrawing() {
    if ((!drawing && !particlePainter) || contextLost) return;
    drawingFailed = false;
    if (emblemReady) { core.classList.remove('has-fallback'); core.classList.add('has-emblem'); }
    resize(true);
    requestRender();
  }
  function watchDrawingContext() {
    const lost = event => {
      event.preventDefault();
      contextLost = true;
      clearTimeout(drawingRecoveryTimer);
      drawingRecoveryTimer = 0;
      core.classList.remove('has-emblem');
      core.classList.add('has-fallback');
    };
    const restored = () => {
      contextLost = false;
      drawingRecoveryAttempts = 0;
      recoverDrawing();
    };
    canvas.addEventListener('contextlost', lost);
    canvas.addEventListener('contextrestored', restored);
    canvas.addEventListener('webglcontextlost', lost);
    canvas.addEventListener('webglcontextrestored', restored);
  }
  function useCanvasFallback() {
    particlePainter?.dispose();
    particlePainter = null;
    const replacement = canvas.cloneNode(false);
    canvas.replaceWith(replacement);
    canvas = replacement;
    drawing = canvas.getContext('2d', { alpha: true, desynchronized: true });
    if (!drawing) { core.classList.remove('has-emblem'); core.classList.add('has-fallback'); }
    contextLost = false;
    frameRateIndex = frameCost = measuredFrames = nextFrameAt = 0;
    watchDrawingContext();
    recoverDrawing();
  }
  watchDrawingContext();
  new ResizeObserver(() => resize()).observe(core);
  function requestRender() {
    if (active && !animation) animation = requestAnimationFrame(render);
  }
  function render(now) {
    animation = 0;
    if (!active) return;
    // The GPU path follows the display's frame clock, including high-refresh
    // screens. The compatible 2D fallback retains a bounded drawing rate.
    if (!particlePainter) {
      if (now + .5 < nextFrameAt) { requestRender(); return; }
      const frameInterval = 1000 / FRAME_RATES[frameRateIndex];
      nextFrameAt = nextFrameAt ? Math.max(nextFrameAt + frameInterval, now + .5) : now + frameInterval;
    }
    const elapsed = lastFrame ? Math.max(0, now - lastFrame) : FRAME_INTERVAL;
    const dt = Math.min(elapsed / 1000, .05);
    lastFrame = now;
    if (analyser && (!lastAudioFrame || now - lastAudioFrame >= 32)) {
      const audioDt = Math.min((now - lastAudioFrame) / 1000 || .033, .1);
      lastAudioFrame = now;
      const level = readAudioLevel(analyser, samples, frequencies, muted || !liveReady || ending);
      inputLevel += (level - inputLevel) * Math.min(1, audioDt * (level > inputLevel ? 18 : 6));
      const spoken = outputAnalyser ? readAudioLevel(outputAnalyser, outputSamples, outputFrequencies, playback.paused || ending) : 0;
      outputLevel += (spoken - outputLevel) * Math.min(1, audioDt * (spoken > outputLevel ? 18 : 8));
      micLevel = Math.max(inputLevel, outputLevel);
      bars.forEach((bar, index) => {
        const input = muted || !liveReady || ending ? 0 : frequencies[2 + index * 3];
        const output = playback.paused || ending ? 0 : (outputFrequencies?.[2 + index * 3] || 0);
        const height = Math.max(2, Math.round(Math.max(input, output) * .06));
        if (meterHeights[index] !== height) {
          meterHeights[index] = height;
          bar.style.transform = `scaleY(${height / 16})`;
        }
      });
      if (liveReady && !ending) {
        if (outputLevel > .055) lastOutputAt = now;
        if (micLevel > .055 || backendThinking) lastActivityAt = now;
        const next = now - lastOutputAt < 300 ? 'speaking' : inputLevel > .055 ? 'listening' : backendThinking ? 'thinking' : 'listening';
        if (next !== state) show(next);
        if (now - lastActivityAt > Math.min(120, Math.max(30, Number(config.idle_timeout_seconds) || 60)) * 1000) live?.end('idle');
      }
    }
    if ((drawing || particlePainter) && size && emblemReady && !contextLost && !drawingFailed && (!reducedMotion.matches || staticPaintDirty)) {
      const began = performance.now();
      try {
        drawCore(dt);
        staticPaintDirty = false;
        if (!reducedMotion.matches && !particlePainter) {
          frameCost += performance.now() - began;
          measuredFrames++;
          if (measuredFrames >= 90) {
            const average = frameCost / measuredFrames;
            // Preserve every particle and its opacity. Under sustained load only
            // adjust frame pacing; the logo must never dissolve to save work.
            if (average > 7 && frameRateIndex < FRAME_RATES.length - 1) {
              frameRateIndex++; lastRateChange = now;
            } else if (average < 3 && frameRateIndex > 0 && now - lastRateChange > 20000) {
              frameRateIndex--; lastRateChange = now;
            }
            frameCost = measuredFrames = 0;
          }
        }
      } catch (_) {
        if (particlePainter && !contextLost) { useCanvasFallback(); requestRender(); return; }
        // A graphics failure must not kill audio metering or require a page reload.
        drawingFailed = true;
        core.classList.remove('has-emblem');
        core.classList.add('has-fallback');
        if (drawingRecoveryAttempts < 3 && !drawingRecoveryTimer) {
          drawingRecoveryAttempts++;
          drawingRecoveryTimer = setTimeout(() => {
            drawingRecoveryTimer = 0;
            if (active && !contextLost) recoverDrawing();
          }, 300 * drawingRecoveryAttempts);
        }
      }
    }
    // show() may already have queued a frame. Always use the single scheduler.
    if ((!reducedMotion.matches && !contextLost && !drawingFailed) || analyser) requestRender();
  }

  function readAudioLevel(meter, data, frequencyData, silent) {
    if (silent) return 0;
    meter.getByteTimeDomainData(data);
    meter.getByteFrequencyData(frequencyData);
    let power = 0;
    for (const sample of data) power += ((sample - 128) / 128) ** 2;
    return Math.min(1, Math.max(0, Math.sqrt(power / data.length) - .003) * 11);
  }

  function drawCore(dt) {
    const stationary = reducedMotion.matches;
    const targetEnergy = mode === 'mic' ? (Number.isFinite(micLevel) ? micLevel : 0) : ({ idle: .12, listening: .24, thinking: .3, speaking: .65 }[state] ?? .12);
    energy += (targetEnergy - energy) * Math.min(1, dt * 4);
    if (!stationary) {
      flowPhase += dt * (.72 + energy * .65);
      updateNeuralLights(dt);
    }
    const voice = mode === 'mic' ? micLevel : state === 'speaking' ? (.5 + .5 * Math.sin(flowPhase * 5)) * energy : 0;
    response += (voice - response) * Math.min(1, dt * 7);
    pointer.strength += ((pointer.active ? 1 : 0) - pointer.strength) * Math.min(1, dt * 12);
    ripple.age += dt;
    const scale = size * .72 / emblemHeight;
    const ctx = drawing;
    if (ctx) {
      ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
      ctx.globalAlpha = 1;
      ctx.globalCompositeOperation = 'source-over';
      ctx.clearRect(0, 0, size, size);
      ctx.save();
      ctx.translate((size - emblemWidth * scale) / 2, (size - emblemHeight * scale) / 2);
      ctx.scale(scale, scale);
    }
    if (stationary) {
      if (ctx) { ctx.drawImage(emblemImage, 0, 0); ctx.restore(); }
      else {
        for (const point of particles) { point.x = point.homeX; point.y = point.homeY; }
        for (const cell of neuralCells) cell.light = 0;
        if (!particlePainter.draw({ particles, size, pixelRatio, emblemWidth, emblemHeight,
          scale, sinPulse: 0, cosPulse: 1, response: 0, lightTheme })) throw new Error('graphics_unavailable');
      }
      return;
    }
    // Only moving particles are painted; no stationary silhouette remains.
    if (ctx) ctx.globalAlpha = .95;
    const amplitude = 1 + energy * .7 + response * 2.1;
    const radius = 84;
    const steps = Math.max(1, Math.ceil(dt / .012));
    const stepTime = dt / steps;
    const damping = Math.exp(-13.5 * stepTime);
    const sinFlow = Math.sin(flowPhase), cosFlow = Math.cos(flowPhase);
    const sinSlow = Math.sin(flowPhase * .7), cosSlow = Math.cos(flowPhase * .7);
    const sinLift = Math.sin(flowPhase * .83), cosLift = Math.cos(flowPhase * .83);
    const sinPulse = Math.sin(flowPhase * 1.6), cosPulse = Math.cos(flowPhase * 1.6);
    for (const point of particles) {
      // Coherent waves reach the whole mark; touch and speech still move every point.
      const drift = amplitude * point.flowWeight;
      let targetX = point.homeX + ((sinFlow * point.waveYCos + cosFlow * point.waveYSin) * 2.2 + (cosSlow * point.waveXCos - sinSlow * point.waveXSin) * 1.7) * drift;
      let targetY = point.homeY + (cosLift * point.phaseCos - sinLift * point.phaseSin) * 3.1 * drift;
      if (point.cell) {
        // Illuminated folds open a little, then settle back with the existing springs.
        targetX += (point.homeX - point.cell.x) * point.cell.light * .065;
        targetY += (point.homeY - point.cell.y) * point.cell.light * .065;
      }
      if (pointer.strength > .001) {
        let dx = targetX - pointer.x, dy = targetY - pointer.y;
        const distanceSquared = dx * dx + dy * dy;
        if (distanceSquared < radius * radius) {
          const distance = Math.sqrt(distanceSquared);
          if (distance < .1) { dx = point.phaseCos; dy = point.phaseSin; }
          const divisor = Math.max(distance, 1);
          const push = (1 - distance / radius) ** 2 * pointer.strength * 38;
          targetX += (dx / divisor - dy / divisor * .22) * push;
          targetY += (dy / divisor + dx / divisor * .22) * push;
        }
      }
      if (ripple.age < 1.8) {
        const dx = point.homeX - ripple.x, dy = point.homeY - ripple.y;
        const distance = Math.max(1, Math.hypot(dx, dy));
        const wave = Math.sin(distance * .065 - ripple.age * 8) * Math.exp(-ripple.age * 2.6) * 7;
        targetX += dx / distance * wave;
        targetY += dy / distance * wave;
      }
      // Small fixed substeps keep return springs consistent across frame rates.
      for (let step = 0; step < steps; step++) {
        point.vx = (point.vx + (targetX - point.x) * 72 * stepTime) * damping;
        point.vy = (point.vy + (targetY - point.y) * 72 * stepTime) * damping;
        point.x += point.vx * stepTime;
        point.y += point.vy * stepTime;
      }
    }
    if (particlePainter) {
      if (!particlePainter.draw({ particles, size, pixelRatio, emblemWidth, emblemHeight,
        scale, sinPulse, cosPulse, response, lightTheme })) throw new Error('graphics_unavailable');
      return;
    }
    // Batch particles by sampled brand color instead of thousands of fill calls.
    for (const group of colorGroups) {
      ctx.fillStyle = group.color;
      ctx.beginPath();
      for (const point of group.points) {
        const radius = point.radius * (1 + (sinPulse * point.phaseCos + cosPulse * point.phaseSin) * .12 + response * .1);
        ctx.moveTo(point.x + radius, point.y);
        ctx.arc(point.x, point.y, radius, 0, Math.PI * 2);
      }
      ctx.fill();
    }
    // Light stays on the moving particles, so touch and speech work together naturally.
    ctx.fillStyle = lightTheme ? 'rgb(153,83,64)' : 'rgb(255,230,209)';
    for (const cell of neuralCells) {
      if (cell.light < .025) continue;
      ctx.globalAlpha = cell.light * .85;
      ctx.beginPath();
      for (const point of cell.points) {
        const radius = point.radius * (1.08 + cell.light * .12);
        ctx.moveTo(point.x + radius, point.y);
        ctx.arc(point.x, point.y, radius, 0, Math.PI * 2);
      }
      ctx.fill();
    }
    ctx.restore();
  }

  function setActive(visible) {
    active = visible && !document.hidden;
    if (!active) {
      stopAllowanceUpdates();
      captions.pause();
      closeMenu();
      clearPointer();
      stop();
      cancelAnimationFrame(animation);
      animation = 0;
      return;
    }
    allowanceFetchAt = 0;
    updateAllowance();
    if (!conversation.hidden) captions.open();
    lastFrame = performance.now();
    nextFrameAt = 0;
    lastAudioFrame = 0;
    if (drawingFailed) recoverDrawing();
    else resize();
    requestRender();
  }
  app.addEventListener('charm:agent-mode', event => {
    setActive(event.detail.active);
    if (!event.detail.active) { closeConversation(); clearTranscript(); }
  });
  document.addEventListener('visibilitychange', () => setActive(!preview.hidden));
  window.addEventListener('pagehide', () => { setActive(false); clearTranscript(); });
  window.addEventListener('pageshow', () => setActive(!preview.hidden));
  new MutationObserver(() => {
    lightTheme = document.documentElement.dataset.theme === 'light';
    syncTheme();
    requestRender();
  }).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  reducedMotion.addEventListener('change', () => { staticPaintDirty = true; clearPointer(); requestRender(); });
  applyAllowance(config.allowance);
  updateAllowance();
  syncTheme();
  show('idle');
  loadEmblem();
  resize();
  requestRender();
})();
