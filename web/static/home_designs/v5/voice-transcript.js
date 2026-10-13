/* Bounded, incremental voice captions. Provider text stays exact and session-local. */
(() => {
  'use strict';
  class CharmVoiceTranscript {
    constructor({ messages, scroll, empty, visible, ar, reducedMotion }) {
      Object.assign(this, { messages, scroll, empty, visible, ar, reducedMotion });
      this.turns = new Map();
      this.dirty = new Set();
      this.characters = 0;
      this.frame = 0;
      this.lastFrame = 0;
      this.follow = true;
      this.lastScrollTop = 0;
      this.manualScroll = false;
      this.measureAgain = false;
      this.tick = this.tick.bind(this);
      // User input takes precedence over following the arriving response.
      scroll.addEventListener('wheel', event => {
        if (event.deltaY < 0) this.follow = false;
      }, { passive: true });
      scroll.addEventListener('pointerdown', () => { this.manualScroll = true; }, { passive: true });
      window.addEventListener('pointerup', () => { this.manualScroll = false; }, { passive: true });
      window.addEventListener('pointercancel', () => { this.manualScroll = false; }, { passive: true });
      scroll.addEventListener('keydown', event => {
        if (['ArrowUp', 'PageUp', 'Home'].includes(event.key)) this.follow = false;
        if (event.key === 'End') { this.follow = true; this.schedule(); }
      });
      scroll.addEventListener('scroll', () => {
        const top = scroll.scrollTop;
        const bottom = scroll.scrollHeight - scroll.clientHeight;
        if (top >= bottom - 4) this.follow = true;
        else if (this.manualScroll || top < this.lastScrollTop - 1) this.follow = false;
        this.lastScrollTop = top;
      }, { passive: true });
    }
    schedule() {
      if (!this.frame && this.visible()) this.frame = requestAnimationFrame(this.tick);
    }
    pause() {
      cancelAnimationFrame(this.frame);
      this.frame = 0;
      this.lastFrame = 0;
    }
    add(update) {
      if (!update || !['user', 'assistant'].includes(update.role) || typeof update.id !== 'string') return;
      const key = update.role + ':' + update.id.slice(0, 160);
      let turn = this.turns.get(key);
      if (!turn && (typeof update.text !== 'string' || !update.text)) return;
      if (!turn) {
        turn = { role: update.role, text: '', shown: 0, final: false, element: null, credit: 0 };
        this.turns.set(key, turn);
      }
      const text = typeof update.text === 'string' ? update.text : '';
      let next = (update.delta ? turn.text + text : text || turn.text).slice(0, 8000);
      if (/[\uD800-\uDBFF]$/.test(next)) next = next.slice(0, -1);
      const replace = !next.startsWith(turn.text);
      this.characters += next.length - turn.text.length;
      turn.text = next;
      turn.final = Boolean(update.final);
      if (replace) turn.replace = true;
      this.dirty.add(key);
      while (this.turns.size > 120 || this.characters > 120000) {
        const oldestKey = this.turns.keys().next().value;
        const oldest = this.turns.get(oldestKey);
        this.characters -= oldest.text.length;
        oldest.element?.remove();
        this.turns.delete(oldestKey);
        this.dirty.delete(oldestKey);
      }
      this.schedule();
    }
    createTurn(turn) {
      turn.element = document.createElement('div');
      turn.element.className = 'voice-turn';
      turn.element.dataset.role = turn.role;
      const label = document.createElement('span');
      label.className = 'voice-turn-label';
      label.textContent = turn.role === 'user' ? (this.ar ? 'أنت' : 'You') : 'Charm';
      const content = document.createElement('p');
      content.className = 'voice-turn-text';
      content.dir = 'auto';
      turn.node = document.createTextNode('');
      content.append(turn.node);
      turn.element.append(label, content);
      this.messages.append(turn.element);
    }
    paint(dt, immediate = false) {
      const began = performance.now();
      let changed = false;
      for (const key of this.dirty) {
        const turn = this.turns.get(key);
        if (!turn) { this.dirty.delete(key); continue; }
        if (!turn.element) this.createTurn(turn);
        if (turn.replace) {
          turn.node.data = '';
          turn.shown = 0;
          turn.credit = 0;
          turn.replace = false;
        }
        const pending = turn.text.length - turn.shown;
        // Reveal real arriving text in small slices. Large provider bursts catch
        // up quickly rather than leaving a long artificial typing backlog.
        turn.credit += Math.max(160, pending / .09) * dt;
        let end = immediate || this.reducedMotion.matches ? turn.text.length
          : Math.min(turn.text.length, turn.shown + Math.floor(turn.credit));
        if (end > turn.shown && end < turn.text.length && /[\uD800-\uDBFF]/.test(turn.text[end - 1])) end++;
        if (end > turn.shown) {
          turn.node.appendData(turn.text.slice(turn.shown, end));
          turn.credit = Math.max(0, turn.credit - (end - turn.shown));
          turn.shown = end;
          changed = true;
        }
        const pendingFlag = String(!turn.final || turn.shown < turn.text.length);
        if (turn.element.dataset.pending !== pendingFlag) turn.element.dataset.pending = pendingFlag;
        if (turn.shown >= turn.text.length) { this.dirty.delete(key); turn.credit = 0; }
        if (!immediate && performance.now() - began >= 3) break;
      }
      const empty = this.turns.size === 0;
      if (this.empty.hidden === empty) this.empty.hidden = !empty;
      return changed;
    }
    tick(now) {
      this.frame = 0;
      if (!this.visible()) { this.lastFrame = 0; return; }
      const dt = this.lastFrame ? Math.max(0, Math.min((now - this.lastFrame) / 1000, .05)) : 1 / 60;
      this.lastFrame = now;
      // Read layout before caption writes. New height is measured on the next
      // frame instead of forcing a synchronous relayout after every text delta.
      const top = this.scroll.scrollTop;
      const target = this.follow ? Math.max(0, this.scroll.scrollHeight - this.scroll.clientHeight) : top;
      const changed = this.paint(dt);
      const distance = target - top;
      const scrolling = this.follow && Math.abs(distance) > .75;
      if (scrolling) {
        const next = this.reducedMotion.matches ? target : top + distance * (1 - Math.exp(-dt / .04));
        this.scroll.scrollTop = Math.abs(target - next) < 1 ? target : next;
        this.lastScrollTop = this.scroll.scrollTop;
      }
      const measure = this.measureAgain;
      this.measureAgain = changed && this.follow;
      if (this.dirty.size || scrolling || this.measureAgain || measure) this.schedule();
      else this.lastFrame = 0;
    }
    open() {
      // Opening retained history shows its exact text immediately.
      this.paint(0, true);
      this.measureAgain = true;
      this.schedule();
    }
    clear() {
      this.pause();
      this.turns.clear();
      this.dirty.clear();
      this.characters = 0;
      this.follow = true;
      this.measureAgain = false;
      this.lastScrollTop = 0;
      this.messages.replaceChildren();
      this.empty.hidden = false;
    }
  }
  window.CharmVoiceTranscript = CharmVoiceTranscript;
})();
