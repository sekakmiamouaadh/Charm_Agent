/* GPT-Live WebRTC transport. Credentials and session configuration stay on Django. */
(() => {
  'use strict';
  class CharmLiveSession {
    constructor(options) {
      this.options = options;
      this.ready = false;
      this.closed = false;
      this.ending = false;
      this.pending = new Map();
      this.backendTasks = new Set();
      this.timers = new Set();
      this.sequence = 0;
      this.finalUsage = null;
      // Only two speaker-group descriptors live here; transcript text belongs
      // to the caller's bounded, current-session UI and is never retained here.
      this.transcriptGroups = { user: null, assistant: null };
      this.transcriptSequence = 0;
      this.outputMode = options.outputMode === 'controlled_tts_v1' ? 'controlled_tts_v1' : 'gpt_live';
      this.replyRevision = -1;
      this.playbackGeneration = 0;
      this.handledReplies = new Set();
      this.cancelledReplies = new Set();
      this.playback = options.playback || null;
      this.thinking = false;
    }
    later(callback, milliseconds) {
      const timer = setTimeout(() => { this.timers.delete(timer); callback(); }, milliseconds);
      this.timers.add(timer);
      return timer;
    }
    clear(timer) { clearTimeout(timer); this.timers.delete(timer); }
    send(type, fields = {}) {
      if (!this.ready || this.events?.readyState !== 'open') return null;
      const event_id = `charm_${++this.sequence}`;
      this.events.send(JSON.stringify({ type, event_id, ...fields }));
      return event_id;
    }
    async start(microphone) {
      this.microphone = microphone;
      microphone.getAudioTracks().forEach(track => { track.enabled = false; });
      this.peer = new RTCPeerConnection();
      const peer = this.peer;
      this.handshakeTimeout = this.later(() => this.fail('connection_timeout'), 35000);
      peer.addEventListener('track', event => {
        if (this.closed || this.outputMode === 'controlled_tts_v1') event.track?.stop();
        else if (event.track?.kind === 'audio') this.options.onOutput?.(new MediaStream([event.track]));
      });
      peer.addEventListener('connectionstatechange', () => {
        if (this.closed) return;
        this.clear(this.disconnectTimeout);
        if (peer.connectionState === 'failed') this.fail('connection_lost');
        if (peer.connectionState === 'disconnected') {
          this.disconnectTimeout = this.later(() => this.fail('connection_lost'), 6000);
        }
      });
      // The provider answers sendonly offers with an inactive audio section.
      // Both modes require duplex negotiation. Only the optional controlled
      // path mutes provider speech; normal calls stream GPT Live directly.
      microphone.getAudioTracks().forEach(track => {
        const transceiver = peer.addTransceiver(track, { direction: 'sendrecv', streams: [microphone] });
        if (transceiver.receiver.track) transceiver.receiver.track.enabled = this.outputMode === 'gpt_live';
      });
      this.events = peer.createDataChannel('oai-events');
      this.events.addEventListener('message', event => {
        if (this.closed) return;
        let message;
        try { message = JSON.parse(event.data); } catch (_) { return; }
        this.receive(message);
      });
      this.events.addEventListener('close', () => {
        if (!this.closed) this.fail('connection_lost');
      });
      this.events.addEventListener('error', () => {
        if (!this.closed) this.fail('connection_lost');
      });
      try {
        const offer = await peer.createOffer();
        if (this.closed) return;
        await peer.setLocalDescription(offer);
        await this.gatherIce();
        if (this.closed) return;
        const sdp = peer.localDescription?.sdp;
        if (!sdp) throw new Error('connection_failed');
        this.abortRequest = new AbortController();
        const response = await fetch(this.options.url, {
          method: 'POST', credentials: 'same-origin', signal: this.abortRequest.signal,
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': this.options.csrf },
          body: JSON.stringify({ sdp, output_mode: this.outputMode }),
        });
        if (this.closed) return;
        let result;
        try { result = await response.json(); } catch (_) { throw new Error('connection_failed'); }
        if (!response.ok) {
          if (result.allowance) this.options.onAllowance?.(result.allowance);
          // Only the app's curated error codes cross into the UI, never raw provider errors.
          throw new Error(result.code || 'connection_failed');
        }
        if (typeof result.session?.id !== 'string' || typeof result.transport?.sdp !== 'string' || result.transport.type !== 'webrtc'
            || result.output_mode !== this.outputMode || !this.ownedUrl(result.ready_url)
            || (this.outputMode === 'controlled_tts_v1' && !this.ownedUrl(result.replies_url))) {
          throw new Error('connection_failed');
        }
        this.sessionId = result.session.id;
        this.closeUrl = result.close_url;
        this.repliesUrl = this.ownedUrl(result.replies_url);
        this.readyUrl = this.ownedUrl(result.ready_url);
        // The server determines the allowance. Null means no application duration cap.
        this.maxDuration = result.max_duration_seconds === null ? null
          : Number.isFinite(result.max_duration_seconds) ? Math.max(0, result.max_duration_seconds)
          : this.options.maxDuration;
        if (result.allowance) this.options.onAllowance?.(result.allowance);
        if (!this.closed) await peer.setRemoteDescription({ type: 'answer', sdp: result.transport.sdp });
        if (!this.closed) await this.waitForObserver();
        if (!this.closed && this.outputMode === 'controlled_tts_v1') this.scheduleReplies(0);
        // HTTP starts GPT-Live. session.start belongs to a different transport.
      } catch (error) {
        if (!this.closed) this.fail(error.message);
      }
    }
    maybeReady() {
      if (this.ready || this.closed || this.ending || !this.providerStarted || !this.observerReady) return;
      this.ready = true;
      this.clear(this.handshakeTimeout);
      this.microphone?.getAudioTracks().forEach(track => { track.enabled = true; });
      const duration = this.maxDuration === undefined ? this.options.maxDuration : this.maxDuration;
      if (Number.isFinite(duration) && duration >= 0) {
        this.durationTimeout = this.later(() => this.end('duration_limit'), duration * 1000);
      }
      this.options.onReady();
    }
    async waitForObserver() {
      const controller = new AbortController();
      this.observerRequest = controller;
      const timeout = this.later(() => controller.abort(),8000);
      try {
        while (!this.closed && !this.ending) {
          const response = await fetch(this.readyUrl,{credentials:'same-origin',cache:'no-store',signal:controller.signal});
          if (!response.ok) throw new Error('connection_failed');
          const result = await response.json();
          if (result.ready === true) {
            if (this.outputMode === 'controlled_tts_v1') {
              const baseline = await this.fetchReplyMetadata(controller.signal);
              if (baseline.closed) throw new Error('connection_lost');
              this.applyReplyMetadata(baseline);
            }
            this.observerReady = true;
            this.maybeReady();
            return;
          }
          await new Promise((resolve,reject) => {
            const abort = () => { this.clear(timer); reject(new Error('connection_timeout')); };
            const timer = this.later(() => { controller.signal.removeEventListener('abort',abort); resolve(); },200);
            controller.signal.addEventListener('abort',abort,{once:true});
            if (controller.signal.aborted) abort();
          });
          if (controller.signal.aborted) throw new Error('connection_timeout');
        }
      } catch (error) {
        if (controller.signal.aborted) throw new Error('connection_timeout');
        throw error;
      } finally { this.clear(timeout); this.observerRequest = null; }
    }
    gatherIce() {
      if (this.peer.iceGatheringState === 'complete') return Promise.resolve();
      return new Promise((resolve, reject) => {
        const peer = this.peer;
        const finish = () => {
          if (peer.iceGatheringState !== 'complete' && !this.closed) return;
          this.clear(timeout);
          peer.removeEventListener('icegatheringstatechange', finish);
          this.cancelIce = null;
          resolve();
        };
        const timeout = this.later(() => {
          peer.removeEventListener('icegatheringstatechange', finish);
          this.cancelIce = null;
          reject(new Error('connection_timeout'));
        }, 10000);
        this.cancelIce = finish;
        peer.addEventListener('icegatheringstatechange', finish);
        finish();
      });
    }
    closeTranscriptGroup(role) {
      const group = this.transcriptGroups[role];
      if (!group) return;
      this.transcriptGroups[role] = null;
      this.options.onTranscript?.({ role, id: group.id, text: '', delta: true, final: true,
        start_ms: group.start, end_ms: group.end });
    }
    forwardTranscript(message, role) {
      if (typeof this.options.onTranscript !== 'function' || typeof message.delta !== 'string' || !message.delta.length) return;
      // GPT-Live emits timed deltas, with no turn/item ID or transcript-done
      // event. Group each speaker independently, using a gap on the SESSION
      // timeline (never a network delivery timeout). "final" closes only this
      // display group; it does not assert that a provider turn was completed.
      const validTime = value => Number.isSafeInteger(value) && value >= 0;
      let start = validTime(message.start_ms) ? message.start_ms : null;
      let end = validTime(message.end_ms) ? message.end_ms : null;
      if (start !== null && end !== null && end < start) { start = null; end = null; }
      let group = this.transcriptGroups[role];
      if (group && start !== null && group.end !== null && start - group.end > 1800) {
        this.closeTranscriptGroup(role);
        group = null;
      }
      if (!group) {
        group = { id: `${role}_${++this.transcriptSequence}`, start, end };
        this.transcriptGroups[role] = group;
      } else {
        // Late fragments still append in delivery order; their earlier timing
        // must not move the group's end backwards or split overlapping speech.
        if (start !== null) group.start = group.start === null ? start : Math.min(group.start, start);
        if (end !== null) group.end = group.end === null ? end : Math.max(group.end, end);
      }
      // Preserve whitespace and repeated words. Bound each untrusted fragment
      // without splitting the UTF-16 surrogate pair at the clipping boundary.
      let text = message.delta.slice(0, 8192);
      if (text.length < message.delta.length && /[\uD800-\uDBFF]$/.test(text)) text = text.slice(0, -1);
      this.options.onTranscript({ role, id: group.id, text, delta: true, final: false,
        start_ms: start, end_ms: end });
    }
    receive(message) {
      if (this.closed || !message || typeof message !== 'object') return;
      if (message.type === 'session.closed') {
        this.finalUsage = message.usage || null;
        this.finish(true);
        return;
      }
      if (message.type === 'session.started') {
        this.providerStarted = true;
        this.maybeReady();
        return;
      }
      const ack = this.pending.get(message.client_event_id || message.error?.client_event_id);
      if (ack && message.type === ack.expected) {
        this.clear(ack.timeout);
        this.pending.delete(message.client_event_id);
        ack.resolve();
        return;
      }
      if (message.type === 'error') {
        if (ack) {
          this.clear(ack.timeout);
          this.pending.delete(message.client_event_id || message.error?.client_event_id);
          ack.reject(new Error('mute_failed'));
        } else {
          this.fail('session_error');
        }
        return;
      }
      if (this.ending) return;
      if (this.outputMode === 'gpt_live') {
        if (message.type === 'session.input_transcript.delta' || message.type === 'session.output_transcript.delta') {
          this.forwardTranscript(message, message.type === 'session.input_transcript.delta' ? 'user' : 'assistant');
          return;
        }
        if (message.type === 'session.delegation.created' && message.delegation?.target === 'responses') {
          if (typeof message.delegation.id === 'string' && message.delegation.id) this.backendTasks.add(message.delegation.id);
        } else if (message.type === 'response.event') {
          const nested = message.event || {}, key = message.delegation_id || nested.response?.id;
          if (typeof key !== 'string' || !key) return;
          if (['response.created', 'response.in_progress'].includes(nested.type)) this.backendTasks.add(key);
          else if (['response.completed', 'response.failed', 'response.incomplete', 'response.cancelled'].includes(nested.type)) this.backendTasks.delete(key);
        }
        this.setThinking(this.backendTasks.size > 0);
        return;
      }
      if (message.type === 'session.input_transcript.delta' || message.type === 'session.output_transcript.delta') {
        if (message.type === 'session.input_transcript.delta' && typeof message.delta === 'string' && message.delta.length) {
          if (Number.isSafeInteger(message.end_ms) && message.end_ms >= 0) {
            this.localInputEnd = Math.max(this.localInputEnd ?? 0, message.end_ms);
          }
          if (typeof message.event_id === 'string' && message.event_id.length <= 128) this.localInputEvent = message.event_id;
          this.cancelPlayback(true);
          this.forwardTranscript(message, 'user');
        }
        return;
      }
      // Provider speech/delegation lifecycle cannot establish a delivered
      // DeepSeek answer. Only owned reply metadata controls captions/thinking.
    }
    metadataCoversInput(result) {
      if (Number.isSafeInteger(this.localInputEnd)) return Number.isSafeInteger(result.input_end_ms)
        && result.input_end_ms >= this.localInputEnd;
      return !this.localInputEvent || result.input_event_id === this.localInputEvent;
    }
    ownedUrl(value) {
      if (typeof value !== 'string') return null;
      try {
        const url = new URL(value, location.href);
        return url.origin === location.origin && !url.username && !url.password ? url.href : null;
      } catch (_) { return null; }
    }
    replyUrl(value, id, kind, index) {
      const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
      const owned = this.ownedUrl(value);
      if (!owned || !uuid.test(id) || !this.repliesUrl) return null;
      const url = new URL(owned), base = new URL(this.repliesUrl);
      if (url.pathname !== base.pathname + id + '/' + kind + '/' || url.hash) return null;
      if (kind === 'audio') return url.search === '?segment=' + index ? owned : null;
      return !url.search ? owned : null;
    }
    setThinking(value) {
      if (this.thinking === value) return;
      this.thinking = value;
      this.options.onThinking?.(value);
    }
    scheduleReplies(delay = 400) {
      if (this.closed || this.ending || !this.repliesUrl || this.replyTimer) return;
      this.replyTimer = this.later(() => { this.replyTimer = null; this.pollReplies(); }, delay);
    }
    async fetchReplyMetadata(signal) {
      const response = await fetch(this.repliesUrl, { credentials: 'same-origin', cache: 'no-store', signal });
      if (!response.ok) throw new Error(response.status === 401 || response.status === 403 ? 'connection_lost' : 'reply_unavailable');
      const result = await response.json();
      if (result.output_mode !== this.outputMode || !Number.isSafeInteger(result.turn_revision) || result.turn_revision < 0
          || typeof result.closed !== 'boolean') throw new Error('reply_unavailable');
      return result;
    }
    async pollReplies() {
      if (this.closed || this.ending || this.replyPoll) return;
      const controller = new AbortController();
      this.replyPoll = controller;
      const timeout = this.later(() => controller.abort(), 8000);
      const generation = this.playbackGeneration;
      try {
        const result = await this.fetchReplyMetadata(controller.signal);
        if (this.closed || this.ending || generation !== this.playbackGeneration) return;
        this.applyReplyMetadata(result);
      } catch (error) {
        if (!this.closed && !this.ending && error.message === 'connection_lost') this.fail('connection_lost');
      } finally {
        this.clear(timeout);
        if (this.replyPoll === controller) this.replyPoll = null;
        this.scheduleReplies();
      }
    }
    applyReplyMetadata(result) {
      if (this.closed || this.ending || result.turn_revision < this.replyRevision) return;
      if (result.closed) { this.finish(false); return; }
      if (!this.metadataCoversInput(result)) { this.setThinking(true); return; }
      if (result.turn_revision !== this.replyRevision) {
        this.cancelPlayback();
        this.replyRevision = result.turn_revision;
      }
      const reply = result.reply;
      this.latestReplyId = typeof reply?.id === 'string' ? reply.id : null;
      if (!reply) { if (this.activePlayback) this.cancelPlayback(); this.setThinking(false); return; }
      if (reply.turn_revision !== result.turn_revision || typeof reply.id !== 'string' || reply.id.length > 160
          || !['pending', 'ready', 'error'].includes(reply.status)) return;
      this.setThinking(reply.status === 'pending');
      if (reply.status === 'pending') return;
      if (typeof reply.text !== 'string' || new TextEncoder().encode(reply.text).byteLength > 16000) return;
      if (!this.captionedReplies?.has(reply.id)) {
        this.captionedReplies ||= new Set(); this.captionedReplies.add(reply.id);
        while (this.captionedReplies.size > 128) this.captionedReplies.delete(this.captionedReplies.values().next().value);
        this.options.onTranscript?.({role:'assistant',id:'backend_' + reply.id,text:reply.text,delta:false,final:true});
      }
      if (reply.status === 'error') { this.options.onPlaybackError?.('speech_unavailable'); return; }
      if (reply.delivered || this.handledReplies.has(reply.id) || this.cancelledReplies.has(reply.id)) return;
      if (!Array.isArray(reply.segments) || !reply.segments.length || reply.segments.length > 32 || !this.replyUrl(reply.ack_url,reply.id,'ack')
          || reply.segments.some((part,index) => !Number.isSafeInteger(part.index) || part.index < 0
             || (index > 0 && part.index <= reply.segments[index-1].index) || !this.replyUrl(part.audio_url,reply.id,'audio',part.index))) {
        this.handledReplies.add(reply.id); this.options.onPlaybackError?.('speech_unavailable'); return;
      }
      this.handledReplies.add(reply.id);
      while (this.handledReplies.size > 128) this.handledReplies.delete(this.handledReplies.values().next().value);
      const playback = {id:reply.id,revision:reply.turn_revision,generation:this.playbackGeneration,
        controllers:new Set(),urls:new Set(),cancelled:false};
      this.activePlayback = playback;
      this.playReply(reply, playback);
    }
    playbackCurrent(playback) {
      return !this.closed && !this.ending && !playback.cancelled && this.activePlayback === playback
        && playback.generation === this.playbackGeneration && playback.revision === this.replyRevision;
    }
    cancelPlayback(humanInput = false) {
      this.playbackGeneration++;
      if (humanInput && this.latestReplyId) this.cancelledReplies.add(this.latestReplyId);
      while (this.cancelledReplies.size > 128) this.cancelledReplies.delete(this.cancelledReplies.values().next().value);
      const playback = this.activePlayback;
      if (playback) {
        playback.cancelled = true;
        this.cancelledReplies.add(playback.id);
        playback.controllers.forEach(controller => controller.abort());
        playback.cancelClip?.();
        playback.urls.forEach(url => URL.revokeObjectURL(url));
      }
      this.activePlayback = null;
      if (this.playback) { this.playback.pause(); this.playback.removeAttribute('src'); this.playback.load?.(); }
      this.options.onPlayback?.(false);
      this.options.onAudioBlocked?.(false);
    }
    async audioSegment(part, playback) {
      if (!this.playbackCurrent(playback)) throw new Error('stale_reply');
      const controller = new AbortController(); playback.controllers.add(controller);
      const timeout = this.later(() => controller.abort(), 45000);
      try {
        const response = await fetch(this.ownedUrl(part.audio_url), {method:'POST',credentials:'same-origin',
          signal:controller.signal,headers:{'X-CSRFToken':this.options.csrf}});
        if (!response.ok) throw new Error('speech_unavailable');
        const length = Number(response.headers.get('Content-Length'));
        if (length > 2 * 1024 * 1024 || !/^audio\/mpeg(?:;|$)/i.test(response.headers.get('Content-Type') || '')) throw new Error('speech_unavailable');
        const reader = response.body?.getReader();
        if (!reader) throw new Error('speech_unavailable');
        const chunks = []; let size = 0;
        for (;;) {
          const {done,value} = await reader.read();
          if (done) break;
          size += value.byteLength;
          if (!this.playbackCurrent(playback) || size > 2 * 1024 * 1024) { await reader.cancel(); throw new Error('speech_unavailable'); }
          chunks.push(value);
        }
        if (!size || !this.playbackCurrent(playback)) throw new Error('stale_reply');
        return new Blob(chunks,{type:'audio/mpeg'});
      } finally { this.clear(timeout); playback.controllers.delete(controller); }
    }
    async verifyPlayback(playback) {
      if (!this.playbackCurrent(playback)) return false;
      const controller = new AbortController(); playback.controllers.add(controller);
      const timeout = this.later(() => controller.abort(),8000);
      try {
        const result = await this.fetchReplyMetadata(controller.signal);
        return this.playbackCurrent(playback) && this.metadataCoversInput(result) && !result.closed && result.turn_revision === playback.revision
          && result.reply?.id === playback.id && result.reply.status === 'ready' && result.reply.delivered === false;
      } finally { this.clear(timeout); playback.controllers.delete(controller); }
    }
    async playClip(blob, playback) {
      if (!this.playbackCurrent(playback) || !this.playback) throw new Error('stale_reply');
      const url = URL.createObjectURL(blob); playback.urls.add(url);
      this.playback.srcObject = null; this.playback.src = url;
      this.options.onOutput?.(this.playback);
      return await new Promise((resolve,reject) => {
        const audio = this.playback;
        let settled = false;
        const timeout = this.later(() => finish(new Error('speech_unavailable')),120000);
        const finish = error => {
          if (settled) return; settled = true;
          this.clear(timeout); audio.removeEventListener('ended',ended); audio.removeEventListener('error',failed);
          playback.cancelClip = null; playback.unblock = null;
          URL.revokeObjectURL(url); playback.urls.delete(url);
          this.options.onPlayback?.(false);
          error ? reject(error) : resolve();
        };
        const ended = () => finish(this.playbackCurrent(playback) ? null : new Error('stale_reply'));
        const failed = () => finish(new Error('speech_unavailable'));
        playback.cancelClip = () => finish(new Error('stale_reply'));
        audio.addEventListener('ended',ended); audio.addEventListener('error',failed);
        const start = async () => {
          if (!await this.verifyPlayback(playback)) throw new Error('stale_reply');
          await audio.play();
          if (!this.playbackCurrent(playback)) { audio.pause(); throw new Error('stale_reply'); }
          this.setThinking(false); this.options.onPlayback?.(true); this.options.onAudioBlocked?.(false);
        };
        start().catch(error => {
          if (error.name === 'NotAllowedError' && this.playbackCurrent(playback)) {
            playback.unblock = async () => { try { await start(); } catch (failure) { finish(failure); } };
            this.options.onAudioBlocked?.(true);
          } else finish(error);
        });
      });
    }
    resumePlayback() { return this.activePlayback?.unblock?.(); }
    async playReply(reply, playback) {
      this.setThinking(true);
      const fetchPart = part => this.audioSegment(part,playback).then(blob => ({blob}),error => ({error}));
      try {
        let fetched = await fetchPart(reply.segments[0]);
        for (let index = 0; index < reply.segments.length; index++) {
          if (fetched.error) throw fetched.error;
          if (!this.playbackCurrent(playback)) throw new Error('stale_reply');
          const next = index + 1 < reply.segments.length ? fetchPart(reply.segments[index+1]) : null;
          await this.playClip(fetched.blob,playback);
          if (next) fetched = await next;
        }
        if (!await this.verifyPlayback(playback)) throw new Error('stale_reply');
        if (!this.playbackCurrent(playback)) throw new Error('stale_reply');
        const controller = new AbortController(); playback.controllers.add(controller);
        const timeout = this.later(() => controller.abort(),8000);
        try {
          const response = await fetch(this.ownedUrl(reply.ack_url), {method:'POST',credentials:'same-origin',
            signal:controller.signal,headers:{'Content-Type':'application/json','X-CSRFToken':this.options.csrf},
            body:JSON.stringify({turn_revision:playback.revision,status:'played'})});
          if (!response.ok) throw new Error('speech_unavailable');
        } finally { this.clear(timeout); playback.controllers.delete(controller); }
      } catch (error) {
        if (this.playbackCurrent(playback)) this.options.onPlaybackError?.('speech_unavailable');
      } finally {
        if (this.activePlayback === playback) { this.cancelPlayback(); this.setThinking(false); }
      }
    }
    setMuted(muted) {
      if (!this.ready || this.ending || this.closed) return Promise.reject(new Error('connection_lost'));
      // Disable capture immediately; re-enable only after the server acknowledges unmute.
      this.microphone.getAudioTracks().forEach(track => { track.enabled = false; });
      return new Promise((resolve, reject) => {
        const id = this.send(muted ? 'session.input_audio.mute' : 'session.input_audio.unmute');
        if (!id) { reject(new Error('connection_lost')); return; }
        const timeout = this.later(() => {
          this.pending.delete(id);
          reject(new Error('mute_failed'));
        }, 6000);
        this.pending.set(id, {
          expected: muted ? 'session.input_audio.muted' : 'session.input_audio.unmuted', timeout, reject,
          resolve: () => {
            if (!this.closed && !this.ending) this.microphone.getAudioTracks().forEach(track => { track.enabled = !muted; });
            resolve();
          },
        });
      });
    }
    end(reason = 'user') {
      if (this.closed || this.ending) return;
      this.ending = true;
      this.cancelPlayback();
      this.endReason = reason;
      this.microphone?.getAudioTracks().forEach(track => { track.enabled = false; });
      this.options.onEnding(reason);
      this.requestServerClose();
      if (!this.send('session.close')) { this.finish(false); return; }
      this.closeTimeout = this.later(() => this.finish(false), 15000);
    }
    fail(code) {
      if (this.closed) return;
      this.failure = code;
      this.requestServerClose();
      this.send('session.close');
      this.finish(false);
    }
    dispose() {
      if (this.closed) return;
      this.requestServerClose();
      this.send('session.close');
      this.finish(false, true);
    }
    requestServerClose() {
      if (this.serverCloseSent || typeof this.closeUrl !== 'string') return;
      // The account-bound receipt requests closure only. Authoritative usage
      // comes from the provider over the server's sideband connection.
      let url;
      try { url = new URL(this.closeUrl, location.href); } catch (_) { return; }
      if (url.origin !== location.origin) return;
      this.serverCloseSent = true;
      fetch(url.href, { method: 'POST', credentials: 'same-origin', keepalive: true,
        headers: { 'X-CSRFToken': this.options.csrf } }).catch(() => {});
    }
    finish(confirmed, silent = false) {
      if (this.closed) return;
      this.closed = true;
      this.cancelPlayback();
      this.replyPoll?.abort();
      this.observerRequest?.abort();
      this.setThinking(false);
      this.ready = false;
      this.closeTranscriptGroup('user');
      this.closeTranscriptGroup('assistant');
      this.timers.forEach(timer => clearTimeout(timer));
      this.timers.clear();
      this.cancelIce?.();
      this.abortRequest?.abort();
      this.pending.forEach(item => item.reject(new Error('connection_lost')));
      this.pending.clear();
      this.microphone?.getTracks().forEach(track => track.stop());
      this.peer?.getReceivers().forEach(receiver => receiver.track?.stop());
      this.events?.close();
      this.peer?.close();
      if (!silent) this.options.onClosed({ confirmed, usage: this.finalUsage, reason: this.endReason, error: this.failure });
    }
  }
  window.CharmLiveSession = CharmLiveSession;
})();
